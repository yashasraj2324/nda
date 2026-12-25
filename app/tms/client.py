"""HTTP client for the Dellivery TMS. Behaviour and traps: docs/tms-api.md.

One client per API key. Every request first takes a slot from the database rate
limiter (shared by all instances, one budget per tenant, lower ceilings for lower
priorities). Reads retry with backoff and jitter until the deadline; a write is
exactly one attempt. The key is only ever put in the Authorization header: no
exception or log line here carries it, a URL or a response body.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from json import loads
from typing import Any, Callable, Iterator
from urllib.parse import quote

import httpx
from pydantic import SecretStr, ValidationError

from app.contracts import (
    RATE_CEILING,
    Action,
    Clock,
    Deadline,
    NdrEvent,
    NdrPage,
    PincodeInfo,
    Priority,
    Shipment,
    Store,
    TmsError,
    TmsUnavailable,
)

log = logging.getLogger("app.tms")

ATTEMPT_TIMEOUT_S = 8.0  # per connect/read/write; observed latency is 0.1 to 2.2 s
ATTEMPT_TOTAL_S = 20.0  # a trickled response cannot keep one attempt open past this
DEFAULT_BUDGET_S = 60.0  # when the caller gives no deadline
MAX_READ_ATTEMPTS = 6
BACKOFF_BASE_S = 0.5
BACKOFF_CAP_S = 8.0
DEFAULT_RETRY_AFTER_S = 5.0
MIN_CALL_S = 0.05  # less time than this left: do not start a request


class Unavailable(TmsUnavailable):
    """TmsUnavailable with a short code for the outbox and the timeline."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class NotApplied(Unavailable):
    """The request certainly did not take effect: no slot in time, or a 429."""


class HttpTmsClient:
    def __init__(self, tenant_id: str, api_key: SecretStr, http: httpx.Client, store: Store,
                 clock: Clock, sleep: Callable[[float], None], rng: random.Random) -> None:
        self.tenant_id = tenant_id
        self._key = api_key
        self._http = http
        self._store = store
        self._clock = clock
        self._sleep = sleep
        self._rng = rng

    def __repr__(self) -> str:
        return f"HttpTmsClient({self.tenant_id})"

    # -- transport ------------------------------------------------------------
    def _budget(self, deadline: Deadline | None) -> Deadline:
        return deadline or Deadline(at=self._clock.now() + timedelta(seconds=DEFAULT_BUDGET_S))

    def _wait_for_slot(self, priority: Priority, deadline: Deadline) -> None:
        while True:
            now = self._clock.now()
            wait = self._store.rate.try_acquire(self.tenant_id, now=now,
                                                ceiling=RATE_CEILING[priority])
            if wait <= 0:
                return
            wait += self._rng.uniform(0.01, 0.25)  # waiters should not wake together
            if wait + MIN_CALL_S >= deadline.remaining_s(now):
                raise NotApplied("RATE_LIMITED")
            self._sleep(wait)

    def _retry_after(self, response: httpx.Response) -> float:
        value = response.headers.get("retry-after", "").strip()
        try:
            return min(max(float(value), 0.0), 3600.0)
        except ValueError:
            pass
        try:
            at: datetime = parsedate_to_datetime(value)
            return min(max((at - self._clock.now()).total_seconds(), 0.0), 3600.0)
        except (TypeError, ValueError):
            return DEFAULT_RETRY_AFTER_S

    def _once(self, method: str, path: str, *, priority: Priority, deadline: Deadline,
              params: dict[str, Any] | None = None, json: dict[str, Any] | None = None,
              headers: dict[str, str] | None = None) -> Any:
        """One HTTP attempt. Parsed 2xx JSON, or TmsError / Unavailable."""
        self._wait_for_slot(priority, deadline)
        remaining = deadline.remaining_s(self._clock.now())
        if remaining < MIN_CALL_S:
            raise NotApplied("DEADLINE")
        give_up_at = time.monotonic() + ATTEMPT_TOTAL_S  # real time, not the clock
        try:
            with self._http.stream(
                    method, path, params=params, json=json,
                    headers={"Authorization": f"Bearer {self._key.get_secret_value()}",
                             **(headers or {})},
                    timeout=min(ATTEMPT_TIMEOUT_S, remaining)) as response:
                content = bytearray()
                for chunk in response.iter_bytes():
                    content += chunk
                    if time.monotonic() > give_up_at:
                        raise Unavailable("TIMEOUT")
        except httpx.TimeoutException:
            raise Unavailable("TIMEOUT") from None
        except httpx.HTTPError:
            raise Unavailable("TRANSPORT") from None
        status = response.status_code
        if status == 429:
            until = self._clock.now() + timedelta(seconds=self._retry_after(response))
            self._store.rate.block(self.tenant_id, until)
            log.warning("tms rate limited", extra={"tenant_id": self.tenant_id})
            raise NotApplied("HTTP_429")
        if 400 <= status < 500 and status != 408:
            code, message = "HTTP_ERROR", ""
            try:
                error = loads(bytes(content))["error"]
                code, message = str(error["code"]), str(error.get("message", ""))
            except (ValueError, KeyError, TypeError):
                pass
            raise TmsError(status, code, message)
        if not 200 <= status < 300:
            raise Unavailable(f"HTTP_{status}")
        try:
            return loads(bytes(content))
        except ValueError:
            raise Unavailable("BAD_RESPONSE") from None

    def _read(self, path: str, parse: Callable[[Any], Any], *, priority: Priority,
              deadline: Deadline | None, method: str = "GET",
              params: dict[str, Any] | None = None, json: dict[str, Any] | None = None) -> Any:
        """For calls that are safe to repeat: retry 429, 5xx and transport errors."""
        deadline = self._budget(deadline)
        failures = 0
        while True:
            try:
                body = self._once(method, path, priority=priority, deadline=deadline,
                                  params=params, json=json)
                try:
                    return parse(body)
                except ValidationError:
                    # The error text would echo the payload, which holds PII.
                    raise Unavailable("BAD_RESPONSE") from None
            except Unavailable as exc:
                if exc.code in ("RATE_LIMITED", "DEADLINE"):
                    raise  # there is no time left to wait
                failures += 1
                if failures >= MAX_READ_ATTEMPTS:
                    raise
                # A 429 is paced by the limiter (Retry-After); only add jitter.
                delay = (self._rng.uniform(0, BACKOFF_BASE_S) if exc.code == "HTTP_429" else
                         self._rng.uniform(0.5, 1.0)
                         * min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2 ** (failures - 1)))
                if delay + MIN_CALL_S >= deadline.remaining_s(self._clock.now()):
                    raise
                self._sleep(delay)

    # -- reads ----------------------------------------------------------------
    def list_ndrs(self, *, page: int, status: str = "open", per_page: int = 50,
                  priority: Priority = Priority.POLL,
                  deadline: Deadline | None = None) -> NdrPage:
        return self._read("/v1/ndr", NdrPage.model_validate, priority=priority, deadline=deadline,
                          params={"status": status, "page": page, "per_page": per_page})

    def iter_ndr_pages(self, *, start_page: int = 1, status: str = "open",
                       priority: Priority = Priority.POLL,
                       deadline: Deadline | None = None) -> Iterator[NdrPage]:
        """Follows `next_page` to the end. Pages shift while NDRs close (T8), so
        the consumer dedupes by ndr_id."""
        page: int | None = start_page
        while page is not None:
            result = self.list_ndrs(page=page, status=status, priority=priority,
                                    deadline=deadline)
            yield result
            page = result.next_page if result.next_page and result.next_page > page else None

    def find_ndr(self, awb: str, *, priority: Priority = Priority.LIVE,
                 deadline: Deadline | None = None) -> NdrEvent | None:
        page = self._read("/v1/ndr", NdrPage.model_validate, priority=priority,
                          deadline=deadline, params={"awb": awb})
        return next((ndr for ndr in page.data if ndr.awb == awb), None)

    def get_shipment(self, awb: str, *, priority: Priority = Priority.LIVE,
                     deadline: Deadline | None = None) -> Shipment:
        def parse(body: Any) -> Shipment:
            shipment = Shipment.model_validate(body)
            if shipment.awb != awb:
                raise Unavailable("WRONG_AWB")
            return shipment

        return self._read(f"/v1/shipments/{quote(awb, safe='')}", parse,
                          priority=priority, deadline=deadline)

    def check_pincode(self, pincode: str, *, deadline: Deadline | None = None) -> PincodeInfo:
        return self._read(f"/v1/pincodes/{quote(pincode, safe='')}", PincodeInfo.model_validate,
                          priority=Priority.LIVE, deadline=deadline)

    # -- writes ---------------------------------------------------------------
    def send_write(self, *, awb: str, action: Action, body: dict[str, Any], key: str,
                   deadline: Deadline | None = None) -> Shipment:
        """Exactly one HTTP attempt. Only app/writeback calls this."""
        data = self._once("POST", f"/v1/shipments/{quote(awb, safe='')}/{action.value}",
                          priority=Priority.WRITE, deadline=self._budget(deadline),
                          json=body, headers={"Idempotency-Key": key})
        try:
            shipment = Shipment.model_validate(data)
        except ValidationError:
            raise Unavailable("BAD_RESPONSE") from None
        if shipment.awb != awb:  # T1: a reused key answers with another shipment
            raise Unavailable("WRONG_AWB")
        return shipment

    def register_webhook(self, url: str) -> None:
        self._read("/v1/webhooks", lambda body: body, method="POST", json={"url": url},
                   priority=Priority.LIVE, deadline=None)


class HttpTmsClientFactory:
    """`transport`, `sleep` and `rng` exist for tests."""

    def __init__(self, base_url: str, store: Store, clock: Clock, *,
                 transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 rng: random.Random | None = None) -> None:
        self._http = httpx.Client(base_url=base_url.rstrip("/"), transport=transport,
                                  follow_redirects=False)
        self._store = store
        self._clock = clock
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._clients: dict[str, HttpTmsClient] = {}
        self._lock = threading.Lock()

    @property
    def sleep(self) -> Callable[[float], None]:
        return self._sleep

    def for_tenant(self, tenant_id: str) -> HttpTmsClient:
        with self._lock:
            client = self._clients.get(tenant_id)
            if client is None:
                client = HttpTmsClient(tenant_id, self._store.tenants.api_key(tenant_id),
                                       self._http, self._store, self._clock, self._sleep, self._rng)
                self._clients[tenant_id] = client
            return client
