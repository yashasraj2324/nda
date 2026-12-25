"""/api/internal/tick (bearer CRON_SECRET) and /api/tms/webhook/{WEBHOOK_SECRET}."""

from __future__ import annotations

import json
import logging
import re
import secrets

from fastapi import APIRouter, HTTPException, Request
from pydantic import SecretStr
from starlette.concurrency import run_in_threadpool

log = logging.getLogger("app.ingest")

MAX_BODY = 64 * 1024
_FIELD = re.compile(r"[A-Za-z_]{1,32}")

router = APIRouter()


def _same(given: str, expected: SecretStr) -> bool:
    return secrets.compare_digest(given.encode(), expected.get_secret_value().encode())


@router.api_route("/api/internal/tick", methods=["GET", "POST"], include_in_schema=False)
def tick(request: Request) -> dict:
    container = request.app.state.container
    secret = container.settings.cron_secret
    if secret is None:
        raise HTTPException(503, "tick disabled: CRON_SECRET is not set")
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not _same(token, secret):
        raise HTTPException(401, "unauthorized")
    budget = container.settings.tick_budget_s
    return container.ingest.tick(deadline=container.deadline(budget)).model_dump()


@router.post("/api/tms/webhook/{secret}")
async def webhook(secret: str, request: Request) -> dict:
    container = request.app.state.container
    expected = container.settings.webhook_secret
    if expected is None or not _same(secret, expected):
        raise HTTPException(404)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise HTTPException(413)
    try:
        payload = json.loads(bytes(body))
    except (ValueError, RecursionError):
        payload = None
    if isinstance(payload, list):
        payload = {"items": payload}
    if not isinstance(payload, dict):
        log.warning("webhook body is not a JSON object")
        return {"ok": True}
    # The shape is unverified: note the field names (never values) to document it.
    log.info("webhook received",
             extra={"fields": sorted(k for k in payload if _FIELD.fullmatch(k))[:20]})
    deadline = container.deadline(container.settings.tick_budget_s)
    await run_in_threadpool(container.ingest.on_webhook, payload, deadline=deadline)
    return {"ok": True}
