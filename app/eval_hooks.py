"""Test hooks for the graders. Same AgentService path as real chat.

app/main.py includes this router only when ENABLE_EVAL_HOOKS=1; the dependency
repeats the check so including it by mistake still gives 404.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.agent.service import ConversationBusy, ConversationNotFound, NdrNotFound
from app.contracts import Channel, TmsError, TmsUnavailable, TurnResult


def _enabled(request: Request) -> None:
    if not request.app.state.settings.enable_eval_hooks:
        raise HTTPException(404)


router = APIRouter(prefix="/api/eval", dependencies=[Depends(_enabled)])


class StartBody(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    awb: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")  # goes in a URL
    tms_api_key: SecretStr = Field(min_length=1, max_length=256)


class MessageBody(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    text: str = Field(max_length=2000)


def _messages(result: TurnResult) -> list[dict[str, str]]:
    return [{"text": m.text} for m in result.messages]


def _run(call) -> TurnResult:
    """Errors carry fixed text: never the key, the input or a TMS message."""
    try:
        return call()
    except NdrNotFound:
        raise HTTPException(404, "no NDR for this shipment") from None
    except ConversationNotFound:
        raise HTTPException(404, "no such conversation") from None
    except ConversationBusy:
        raise HTTPException(409, "conversation is busy, retry") from None
    except TmsError as exc:
        if exc.status in (401, 403):
            raise HTTPException(401, "the TMS refused the API key") from None
        if exc.status == 404:
            raise HTTPException(404, "the TMS has no such shipment") from None
        raise HTTPException(502, "the TMS refused the request") from None
    except TmsUnavailable:
        raise HTTPException(503, "the TMS is unavailable, retry") from None


@router.post("/conversations")
def start(body: StartBody, request: Request) -> dict:
    container = request.app.state.container
    tenant_id = container.store.tenants.register(body.tms_api_key)
    result = _run(lambda: container.agent.start_conversation(
        tenant_id, body.awb, channel=Channel.EVAL, deadline=container.deadline()))
    return {"conversation_id": result.conversation_id, "messages": _messages(result)}


@router.post("/conversations/{conversation_id}/messages")
def message(conversation_id: str, body: MessageBody, request: Request) -> dict:
    container = request.app.state.container
    result = _run(lambda: container.agent.handle_message(
        conversation_id, body.text, deadline=container.deadline()))
    return {"messages": _messages(result)}
