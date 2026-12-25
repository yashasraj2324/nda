"""A fake TMS with the sandbox's observed behaviour (docs/tms-api.md): the key is
global to the tenant and a reused key replays the first response (T1, T2), a
second re-attempt with a new key is accepted (T3, T4), pages of at most 50.

Faults are scripted per endpoint ("reattempt", "shipment", "list") or random:
  "500", "429"   answered with that status, nothing applied
  "drop_before"  connection fails, nothing applied
  "drop_after"   the request is applied, then the response is lost
"""

from __future__ import annotations

import json
import random
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

KEY = "test-key-not-real"


class Crash(BaseException):
    """The process dies here: nothing may catch it."""


class Clock:
    """Fake time; `sleep` advances it."""

    def __init__(self) -> None:
        self.at = datetime(2026, 12, 25, 6, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self.at

    def sleep(self, seconds: float) -> None:
        self.at += timedelta(seconds=seconds)


class FakeTms:
    def __init__(self, ndrs: int = 3, *, error_rate: float = 0.0, seed: int = 7) -> None:
        self.shipments: dict[str, dict[str, Any]] = {}
        self.ndrs: list[dict[str, Any]] = []
        for i in range(ndrs):
            awb = f"AWB{i:05d}"
            address = {"line1": "1 Test Street", "city": "Pune", "pincode": "400010"}
            self.shipments[awb] = {
                "awb": awb, "brand": "Acme", "status": "NDR", "payment_mode": "COD",
                "cod_amount": 100, "address": address, "next_attempt": None,
                "opted_out": False, "timeline": []}
            self.ndrs.append({
                "ndr_id": f"NDR{i:05d}", "awb": awb, "brand": "Acme",
                "reason_code": "CUSTOMER_NOT_REACHABLE", "attempted_at": "2026-12-24T10:00:00Z",
                "payment_mode": "COD", "customer": {"name": "Test"}, "address": address})
        self.faults: dict[str, list[str]] = defaultdict(list)
        self.error_rate = error_rate
        self.rng = random.Random(seed)
        self.cache: dict[str, dict[str, Any]] = {}
        self.webhooks: list[str] = []  # registrations; nothing is ever delivered
        self.calls: list[tuple[str, str]] = []  # (method, endpoint)
        self.posts: list[tuple[str, bytes]] = []  # (idempotency key, raw body) received

    # -- inspection -----------------------------------------------------------
    def scheduled(self, awb: str = "AWB00000") -> int:
        return sum(e["event"] == "REATTEMPT_SCHEDULED" for e in self.shipments[awb]["timeline"])

    def count(self, endpoint: str) -> int:
        return sum(e == endpoint for _, e in self.calls)

    # -- transport ------------------------------------------------------------
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {KEY}"
        parts = request.url.path.strip("/").split("/")
        endpoint = ("list" if parts == ["v1", "ndr"] else
                    "shipment" if request.method == "GET" else parts[-1])
        self.calls.append((request.method, endpoint))
        if request.method == "POST":
            self.posts.append((request.headers.get("idempotency-key", ""), request.content))

        fault = self.faults[endpoint].pop(0) if self.faults[endpoint] else None
        if fault is None and self.rng.random() < self.error_rate:
            choices = ["500", "429"]
            if request.method == "POST":
                choices += ["drop_before", "drop_after"]
            fault = self.rng.choice(choices)
        if fault == "500":
            return _error(500, "INTERNAL")
        if fault == "429":
            return _error(429, "RATE_LIMITED", {"Retry-After": "3"})
        if fault == "drop_before":
            raise httpx.ConnectError("dropped", request=request)

        if endpoint == "list":
            response = self._list(request.url.params)
        elif endpoint == "shipment":
            shipment = self.shipments.get(parts[-1])
            response = (httpx.Response(200, json=shipment) if shipment
                        else _error(404, "NOT_FOUND"))
        elif endpoint == "webhooks":
            self.webhooks.append(json.loads(request.content)["url"])
            response = httpx.Response(200, json=json.loads(request.content))
        else:
            response = self._write(request, parts[2], endpoint)

        if fault == "drop_after":
            raise httpx.ReadTimeout("response lost", request=request)
        if fault == "crash_after":
            raise Crash()
        return response

    def _list(self, params: httpx.QueryParams) -> httpx.Response:
        if "awb" in params:
            data = [dict(n, status="open") for n in self.ndrs if n["awb"] == params["awb"]]
            return httpx.Response(200, json={"data": data, "page": 1, "per_page": 1,
                                             "total": len(data), "next_page": None})
        page, per_page = int(params["page"]), min(int(params["per_page"]), 50)
        data = self.ndrs[(page - 1) * per_page:page * per_page]
        more = page * per_page < len(self.ndrs)
        return httpx.Response(200, json={
            "data": data, "page": page, "per_page": per_page, "total": len(self.ndrs),
            "next_page": page + 1 if more else None})

    def _write(self, request: httpx.Request, awb: str, action: str) -> httpx.Response:
        key = request.headers.get("idempotency-key")
        if key in self.cache:
            return httpx.Response(200, json=self.cache[key])
        shipment = self.shipments.get(awb)
        if shipment is None:
            return _error(404, "NOT_FOUND")
        if shipment["opted_out"] and action != "opt-out":
            return _error(409, "OPTED_OUT")
        body = json.loads(request.content)
        if action == "reattempt":
            shipment["status"] = "REATTEMPT_SCHEDULED"
            shipment["next_attempt"] = {"date": body["date"], "slot": body["slot"]}
            event = ("REATTEMPT_SCHEDULED", f"{body['date']} {body['slot']}: {body['note']}")
        elif action == "rto":
            shipment["status"] = "RTO_CONFIRMED"
            event = ("RTO_CONFIRMED", body["reason"])
        elif action == "address":
            shipment["address"] = body
            event = ("ADDRESS_UPDATED", f"{body['line1']}, {body['pincode']}")
        elif action == "payment-mode":
            shipment["payment_mode"] = "PREPAID_PENDING"
            shipment["payment_link"] = f"https://pay.example/{awb}"
            event = ("PAYMENT_LINK_SENT", shipment["payment_link"])
        else:
            shipment["opted_out"] = True
            event = ("CUSTOMER_OPTED_OUT", "")
        shipment["timeline"].append(
            {"at": "2026-12-25T06:00:00Z", "event": event[0], "detail": event[1]})
        answer = {k: v for k, v in shipment.items()
                  if k not in ("brand", "cod_amount", "timeline")}
        if key:
            self.cache[key] = answer = json.loads(json.dumps(answer))
        return httpx.Response(200, json=answer)


def _error(status: int, code: str, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": code}}, headers=headers)
