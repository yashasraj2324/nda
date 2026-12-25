"""App assembly: logging, the Container, routers, console auth, health.

Other owners plug in by creating the modules in docs/architecture.md section 7;
nothing here needs editing. A module that does not exist yet is replaced by a
placeholder and listed under `missing` in /healthz. A module that exists but
fails to import stops the app: that is a bug.
"""

from __future__ import annotations

import base64
import binascii
import importlib
import inspect
import json
import logging
import re
import secrets
import sys
import threading
import time
import traceback
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response

from app.config import Settings, load_settings
from app.contracts import Deadline, KnownPII, RedactedText, SendBlocked
from app.db import open_store

log = logging.getLogger("app")


# -- logging ------------------------------------------------------------------
# A backstop only: the safety redactor (app/safety/redact.py) runs after these.
# Callers must still not log names, addresses or message text.
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Telegram bot token, in a request URL or bare. The redactor may already have
    # turned the digits before the colon into a placeholder.
    (re.compile(r"(api\.telegram\.org/(?:file/)?bot)[^/\s\"']+"), r"\1<SECRET>"),
    (re.compile(r"(?:<(?:PHONE|PINCODE|NUMBER)>|(?<!\d)\d{6,12}):[A-Za-z0-9_<>-]{30,}"), "<SECRET>"),
    (re.compile(r"(t\.me/[^\s?\"']+\?start=)[A-Za-z0-9_<>-]+"), r"\1<SECRET>"),
    (re.compile(r"(?i)(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 <SECRET>"),
    (re.compile(r"nvapi-[A-Za-z0-9_-]+"), "<SECRET>"),
    (re.compile(r"(/api/tms/webhook/)[^\s?\"']+"), r"\1<SECRET>"),
    (re.compile(r"(postgres(?:ql)?://)[^@\s]+@"), r"\1<SECRET>@"),
    (re.compile(r"(?<![A-Za-z0-9])(?:\+?91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?![A-Za-z0-9])"), "<PHONE>"),
    (re.compile(r"(?<![A-Za-z0-9])[1-9]\d{2}\s?\d{3}(?![A-Za-z0-9])"), "<PINCODE>"),
)
_RECORD_ATTRS = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime", "color_message",
                                                              "taskName"}


class JsonFormatter(logging.Formatter):
    """One JSON object per line. Every value passes through `scrub`."""

    def __init__(self, known_secrets: list[str] | None = None,
                 redact: Callable[[str], str] | None = None) -> None:
        super().__init__()
        self.known_secrets = known_secrets or []
        self.redact = redact

    def scrub(self, text: str) -> str:
        for secret in self.known_secrets:
            text = text.replace(secret, "<SECRET>")
        for pattern, replacement in _PATTERNS:
            text = pattern.sub(replacement, text)
        if self.redact:
            try:
                text = self.redact(text)
            except Exception:
                return "<redaction failed>"
        return text

    def _clean(self, value: Any) -> Any:
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, dict):
            return {self.scrub(str(k)): self._clean(v) for k, v in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [self._clean(v) for v in value]
        if isinstance(value, (int, float)):
            return value if self.scrub(str(value)) == str(value) else "<NUMBER>"
        return self.scrub(str(value))

    def format(self, record: logging.LogRecord) -> str:
        try:
            message = record.getMessage()
        except Exception:
            message = "<unformattable log message>"
        line: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": self.scrub(message),
        }
        for key, value in vars(record).items():
            if key not in _RECORD_ATTRS and key not in line:
                line[key] = self._clean(value)
        if record.exc_info and record.exc_info[0]:
            # Type and frames only: exception messages can carry customer input.
            line["exc_type"] = record.exc_info[0].__name__
            line["traceback"] = [f"{f.filename}:{f.lineno} {f.name}"
                                 for f in traceback.extract_tb(record.exc_info[2])]
        return json.dumps(line, ensure_ascii=False, default=str)


_known_secrets: set[str] = set()


def _mask_secrets(text: str) -> str:
    for secret in sorted(_known_secrets, key=len, reverse=True):
        text = text.replace(secret, "<SECRET>")
    for pattern, replacement in _PATTERNS[:3]:  # the Telegram ones
        text = pattern.sub(replacement, text)
    return text


def _mask_value(value: Any) -> Any:
    if isinstance(value, str):
        return _mask_secrets(value)
    if isinstance(value, dict):
        return {_mask_value(k): _mask_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_mask_value(v) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _mask_secrets(str(value))


def _mask_secrets_first() -> None:
    """Mask secrets in what is passed to the logger, before the PII redactor runs:
    it would mask the digits inside a token and leave the rest unrecognisable.
    Only the inputs are changed, so the wrapping order does not matter."""
    original = logging.Logger.makeRecord
    if getattr(original, "_masks_secrets", False):
        return

    def make_record(self: logging.Logger, name: str, level: int, fn: str, lno: int, msg: Any,
                    args: Any, exc_info: Any, func: Any = None, extra: Any = None,
                    sinfo: Any = None) -> logging.LogRecord:
        try:
            message = logging.LogRecord(name, level, fn, lno, msg, args, None).getMessage()
            masked = _mask_secrets(message)
            if masked != message:
                msg, args = masked, ()
            extra = None if extra is None else {k: _mask_value(v) for k, v in extra.items()}
        except Exception:
            msg, args, extra = "<unformattable log message>", (), None
        return original(self, name, level, fn, lno, msg, args, exc_info, func, extra, sinfo)

    make_record._masks_secrets = True  # type: ignore[attr-defined]
    # So that install_log_redaction does not wrap the redactor a second time.
    make_record._redacting = getattr(original, "_redacting", False)  # type: ignore[attr-defined]
    logging.Logger.makeRecord = make_record  # type: ignore[method-assign]


def setup_logging(settings: Settings, redactor: Any = None) -> JsonFormatter:
    _known_secrets.update(s for s in settings.secrets())
    _mask_secrets_first()
    redact = (lambda t: redactor.redact(t, KnownPII()).text) if redactor else None
    formatter = JsonFormatter(settings.secrets(), redact)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    root.handlers = [h for h in root.handlers if type(h) is not logging.StreamHandler] + [handler]
    root.setLevel(settings.log_level.upper())
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers, logger.propagate = [], True
    logging.getLogger("uvicorn.access").disabled = True  # ours logs route templates instead
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)  # URLs carry pincodes
    return formatter


# -- wiring -------------------------------------------------------------------
TELEGRAM_WEBHOOK_PATH = "/api/telegram/webhook"


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class ComponentMissing(RuntimeError):
    pass


class _Missing:
    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, attr: str) -> Any:
        raise ComponentMissing(f"component '{self._name}' is not built yet")


class _NoRedactor:
    """Fail closed: nothing goes to a model until the real redactor exists."""

    def redact(self, text: str, known: KnownPII) -> RedactedText:
        return RedactedText(text="", llm_allowed=False)


class _NoLlm:
    def classify(self, text: Any, ctx: Any, *, deadline: Any) -> None:
        return None


class _NoGuard:
    """Fail closed: no outbound guard, no sending."""

    def violations(self, text: str) -> list[str]:
        raise SendBlocked("outbound guard is not built yet")


@dataclass
class Container:
    """contracts.Container, plus `settings` and the list of absent parts."""

    settings: Settings
    clock: Any
    store: Any
    tms: Any
    writeback: Any
    agent: Any
    channel: Any
    ingest: Any
    redactor: Any
    llm: Any
    guard: Any
    default_tenant_id: str | None
    missing: list[str]
    telegram: Any = None  # contracts.TelegramSender, or None when the bot is off

    def deadline(self, seconds: float | None = None) -> Deadline:
        seconds = self.settings.request_deadline_s if seconds is None else seconds
        return Deadline(at=self.clock.now() + timedelta(seconds=seconds))


def load_optional(module: str, attr: str) -> Any:
    """The attribute, or None if the module (or the attribute) is not there yet."""
    try:
        loaded = importlib.import_module(module)
    except ModuleNotFoundError as exc:
        if exc.name and (module == exc.name or module.startswith(exc.name + ".")):
            return None
        raise  # the module exists but one of its imports does not
    return getattr(loaded, attr, None)


def _construct(factory: Callable, *args: Any, settings: Settings) -> Any:
    """Pass `settings=` only to constructors that declare it."""
    if "settings" in inspect.signature(factory).parameters:
        return factory(*args, settings=settings)
    return factory(*args)


def build_container(settings: Settings, clock: Any = None) -> Container:
    missing: list[str] = []

    def part(name: str, module: str, attr: str, deps: tuple = (), fallback: Any = None) -> Any:
        factory = load_optional(module, attr)
        if factory is None:
            missing.append(name)
            return fallback if fallback is not None else _Missing(name)
        return _construct(factory, *deps, settings=settings)

    clock = clock or SystemClock()
    redactor = part("redactor", "app.safety.redact", "DefaultRedactor", fallback=_NoRedactor())
    setup_logging(settings, None if "redactor" in missing else redactor)
    install = load_optional("app.safety.logs", "install_log_redaction")
    if install:
        install()
    else:
        missing.append("log_redaction")

    store = open_store(settings.database_url, settings.app_secret_key)
    build_llm = load_optional("app.safety.llm", "build_llm")
    if build_llm is None:
        missing.append("llm")
    llm = build_llm(settings) if build_llm else _NoLlm()
    guard = part("guard", "app.safety.guard", "PromiseGuard", fallback=_NoGuard())
    tms = part("tms", "app.tms.client", "HttpTmsClientFactory",
               (settings.tms_base_url, store, clock))
    writeback = part("writeback", "app.writeback.service", "OutboxWriteback", (store, tms, clock))
    telegram = None
    if settings.telegram_enabled:
        sender_class = load_optional("app.channels.telegram", "HttpTelegramSender")
        if sender_class is None:
            missing.append("telegram")
        else:
            telegram = sender_class(settings.telegram_bot_token.get_secret_value())
    channel_class = load_optional("app.channels.web", "WebChannel")
    if channel_class is not None and telegram is not None:
        channel: Any = channel_class(store, guard, clock, telegram=telegram)
    else:
        channel = part("channel", "app.channels.web", "WebChannel", (store, guard, clock))
    agent = part("agent", "app.agent.service", "Agent",
                 (store, tms, writeback, channel, redactor, llm, clock))
    factory = load_optional("app.ingest.service", "NdrIngest")
    if factory is None:
        missing.append("ingest")
        ingest: Any = _Missing("ingest")
    else:
        ingest = factory(store, tms, writeback, agent, clock, settings)

    default_tenant_id = (store.tenants.register(settings.tms_api_key)
                         if settings.tms_api_key else None)
    return Container(settings=settings, clock=clock, store=store, tms=tms, writeback=writeback,
                     agent=agent, channel=channel, ingest=ingest, redactor=redactor, llm=llm,
                     guard=guard, default_tenant_id=default_tenant_id, missing=missing,
                     telegram=telegram)


ROUTERS: tuple[tuple[str, str], ...] = (
    ("ingest_router", "app.ingest.router"),  # /api/internal/tick, /api/tms/webhook/...
    ("chat_router", "app.channels.web"),  # /chat/...
    ("telegram_router", "app.channels.telegram"),  # /api/telegram/..., only when configured
    ("eval_router", "app.eval_hooks"),  # /api/eval/..., only with ENABLE_EVAL_HOOKS=1
    ("console_router", "app.console.router"),  # /console/...
)


# -- periodic tick ------------------------------------------------------------
class Ticker:
    """Calls ingest.tick on an always-on host. All tick state is in the database
    (due times, outbox, cursors, locks), so a restart only delays the next run."""

    def __init__(self, container: Container) -> None:
        self.container = container
        self.interval = container.settings.tick_interval_s
        self.status = "off" if not self.interval else "idle"
        if self.interval and "ingest" in container.missing:
            self.status = "waiting_for_ingest"
        self.last_run_at: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> None:
        try:
            budget = self.container.settings.tick_budget_s
            report = self.container.ingest.tick(deadline=self.container.deadline(budget))
            self.status = "ok"
            log.info("tick", extra={"report": report.model_dump()})
        except Exception:
            self.status = "error"
            log.exception("tick failed")
        self.last_run_at = self.container.clock.now().isoformat(timespec="seconds")

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self.run_once()

    def start(self) -> None:
        if self.status == "waiting_for_ingest":
            log.warning("tick not started: app/ingest is not built yet")
        elif self.interval:
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="ticker", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)


def storage_created_at(container: Container) -> str:
    """Written once per database. Unchanged after a restart means the disk persisted."""
    stored = container.store.cursors.get("storage_created_at")
    if stored is None:
        stored = container.clock.now().isoformat(timespec="seconds")
        container.store.cursors.set("storage_created_at", stored)
    return stored


# -- telegram webhook ---------------------------------------------------------
def register_telegram_webhook(container: Container) -> None:
    """Deployed only: a local run must not repoint the bot. Never raises."""
    settings = container.settings
    if not (settings.deployed and settings.public_base_url and container.telegram):
        return
    url = settings.public_base_url.rstrip("/") + TELEGRAM_WEBHOOK_PATH
    try:
        registered = container.telegram.set_webhook(
            url, settings.telegram_webhook_secret.get_secret_value())
    except Exception as exc:  # the exception text holds the bot token
        log.error("telegram webhook not registered", extra={"error_type": type(exc).__name__})
        return
    if registered:
        log.info("telegram webhook registered")
    else:
        log.error("telegram webhook not registered")


# -- console auth -------------------------------------------------------------
def _is_console(path: str) -> bool:
    return path == "/console" or path.startswith("/console/")


def _check_console(request: Request, settings: Settings) -> Response | None:
    """HTTP basic auth. Any user name; the password is CONSOLE_PASSWORD."""
    if settings.console_password is None:
        return JSONResponse({"error": "console disabled: CONSOLE_PASSWORD is not set"}, 503)
    scheme, _, encoded = request.headers.get("authorization", "").partition(" ")
    password = None
    if scheme.lower() == "basic":
        try:
            password = base64.b64decode(encoded, validate=True).partition(b":")[2]
        except (binascii.Error, ValueError):
            pass
    expected = settings.console_password.get_secret_value().encode()
    if password is None or not secrets.compare_digest(password, expected):
        return Response("Authentication required", 401,
                        {"WWW-Authenticate": 'Basic realm="Dellivery ops", charset="UTF-8"'})
    # The browser re-sends basic auth on cross-site form posts: refuse those.
    origin = request.headers.get("origin")
    if (request.method not in ("GET", "HEAD", "OPTIONS") and origin
            and urlsplit(origin).netloc != request.headers.get("host")):
        return JSONResponse({"error": "cross-origin request refused"}, 403)
    return None


# -- app ----------------------------------------------------------------------
def create_app(settings: Settings | None = None, clock: Any = None) -> FastAPI:
    settings = settings or load_settings()
    setup_logging(settings)
    container = build_container(settings, clock)

    ticker = Ticker(container)
    storage_created_at(container)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        ticker.start()
        # In a thread: a slow Telegram must not delay the health check.
        threading.Thread(target=register_telegram_webhook, args=(container,),
                         name="telegram-webhook", daemon=True).start()
        try:
            yield
        finally:
            ticker.stop()

    docs = {} if not settings.deployed else {"docs_url": None, "redoc_url": None, "openapi_url": None}
    app = FastAPI(title="Dellivery NDR Rescue", lifespan=lifespan, **docs)
    app.state.ticker = ticker
    app.state.settings = settings
    app.state.container = container

    @app.middleware("http")
    async def guard_and_log(request: Request, call_next: Callable) -> Response:
        started = time.perf_counter()
        response = _check_console(request, settings) if _is_console(request.url.path) else None
        if response is None:
            try:
                response = await call_next(request)
            except Exception:
                log.exception("unhandled error")
                response = JSONResponse({"error": "internal error"}, 500)
        route = request.scope.get("route")
        log.info("request", extra={
            "method": request.method,
            "route": getattr(route, "path", "<unmatched>"),  # never the raw path
            "status": response.status_code,
            "duration_ms": int((time.perf_counter() - started) * 1000),
        })
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> Response:
        # The default echoes the input back, which may hold a TMS key.
        errors = [{"loc": list(e.get("loc", ())), "type": e.get("type")} for e in exc.errors()]
        return JSONResponse({"detail": errors}, 422)

    @app.exception_handler(ComponentMissing)
    async def not_built(request: Request, exc: ComponentMissing) -> Response:
        log.error(str(exc))
        return JSONResponse({"error": str(exc)}, 503)

    @app.get("/healthz")
    @app.get("/health")
    def healthz() -> Response:
        created_at = None
        try:
            container.store.ping()
            created_at = storage_created_at(container)
            database = "ok"
        except Exception:
            log.exception("database ping failed")
            database = "error"
        return JSONResponse(
            {"status": "ok" if database == "ok" else "error", "database": database,
             "missing": container.missing,
             "storage_created_at": created_at,
             "tick": {"status": ticker.status, "interval_s": ticker.interval,
                      "last_run_at": ticker.last_run_at},
             "llm_key_set": settings.nvidia_api_key is not None,
             "eval_hooks": settings.enable_eval_hooks},
            200 if database == "ok" else 503)

    for name, module in ROUTERS:
        if name == "eval_router" and not settings.enable_eval_hooks:
            continue
        if name == "telegram_router" and not settings.telegram_enabled:
            continue
        router = load_optional(module, "router")
        if router is None:
            container.missing.append(name)
        else:
            app.include_router(router)

    log.info("app started", extra={"missing_components": container.missing})
    return app


app = create_app()
