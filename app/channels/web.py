"""WebChannel: the single outbound path. Checks opt-out and the guard, then stores
the message and a timeline event. No chat UI or `router` yet."""

from __future__ import annotations

import uuid

from app.contracts import (
    Clock, Conversation, Message, OutboundGuard, OutboundMessage, Sender, SendBlocked,
    State, Store, TimelineEvent, TimelineKind,
)


class WebChannel:
    def __init__(self, store: Store, guard: OutboundGuard, clock: Clock) -> None:
        self.store, self.guard, self.clock = store, guard, clock

    def send(self, conversation: Conversation, message: OutboundMessage, *,
             sender: Sender = Sender.AGENT,
             is_opt_out_confirmation: bool = False) -> Message:
        ndr = self.store.ndrs.get(conversation.tenant_id, conversation.ndr_id)
        if ndr is None:
            raise SendBlocked("cannot check opt-out: unknown NDR")
        if is_opt_out_confirmation:
            template = message.template_id
            if template is None or any(m.template_id == template for m in
                                       self.store.conversations.messages(conversation.id)):
                raise SendBlocked("opt-out already confirmed")
        elif (conversation.state is State.OPTED_OUT
              or self.store.opt_outs.is_opted_out(conversation.tenant_id, ndr.customer.phone)):
            raise SendBlocked("customer is opted out")
        if self.guard.violations(message.text):
            raise SendBlocked("text failed the outbound guard")

        now = self.clock.now()
        stored = Message(id=uuid.uuid4().hex, conversation_id=conversation.id, sender=sender,
                         text=message.text, template_id=message.template_id, at=now)
        self.store.conversations.add_message(stored)
        self.store.timeline.append(TimelineEvent(
            id=f"{int(now.timestamp() * 1_000_000):017d}-{uuid.uuid4().hex[:8]}",
            tenant_id=conversation.tenant_id, awb=conversation.awb, ndr_id=conversation.ndr_id,
            conversation_id=conversation.id, kind=TimelineKind.MESSAGE_OUT,
            data={"sender": sender.value, "template_id": message.template_id}, at=now))
        return stored
