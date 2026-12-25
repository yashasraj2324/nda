"""Reviewed replies. English only; NONE HAS HAD A HUMAN REVIEW YET.

Nothing here may promise a refund, discount or free delivery, and only `booked`
may say a re-attempt is done.
"""

from __future__ import annotations

from datetime import date

from app.contracts import OutboundMessage, Slot

_ASK = "Which day and time should we try again: morning, afternoon or evening? For example, \"tomorrow evening\"."

EN: dict[str, str] = {
    "open.CUSTOMER_NOT_REACHABLE": "{greeting} this is the delivery assistant for your {brand} order. We could not reach you at the last delivery attempt. " + _ASK,
    "open.ADDRESS_ISSUE": "{greeting} this is the delivery assistant for your {brand} order. The last delivery attempt failed because of an address problem. " + _ASK,
    "open.FUTURE_DELIVERY_REQUESTED": "{greeting} this is the delivery assistant for your {brand} order. We understand you want it delivered later. " + _ASK,
    "open.CUSTOMER_REFUSED": "{greeting} this is the delivery assistant for your {brand} order. It was marked as not accepted at the door. If you still want it: " + _ASK,
    "open.COD_NOT_READY": "{greeting} this is the delivery assistant for your {brand} order. The last attempt failed because the cash payment was not ready. " + _ASK,
    "open.other": "{greeting} this is the delivery assistant for your {brand} order. The last delivery attempt did not succeed. " + _ASK,
    "ask_slot": "Sure, {day}. Which time works: {slots}?",
    "ask_day": "Sure, {slot}. Which day works: {days}?",
    "confirm": "Please confirm: we try your delivery again on {day}, {slot}. Reply YES to confirm, or send another day and time.",
    "no_ack": "No problem, nothing has been booked. " + _ASK,
    "clarify": "Sorry, I did not understand that. " + _ASK,
    "clarify_confirm": "Sorry, I did not understand that. Should we try again on {day}, {slot}? Please reply YES or NO.",
    "reject.sunday": "Sorry, we do not deliver on Sunday. We can try on {days} (morning, afternoon or evening). Which works for you?",
    "reject.out_of_window": "Sorry, we can only book within the next 3 days. We can try on {days} (morning, afternoon or evening). Which works for you?",
    "reject.day_over": "Sorry, no time slots are left for that day. We can try on {days} (morning, afternoon or evening). Which works for you?",
    "reject.slot_over": "Sorry, the {slot} slot today has already passed. For today you can choose {slots}, or pick another day: {days}. Which works for you?",
    "booked": "Done. Your delivery re-attempt is booked for {day}, {slot}.",
    "processing": "Your request for {day}, {slot} is being processed. It is not confirmed yet. Our team will check it.",
    "already_booked": "Your re-attempt is booked for {day}, {slot}.",
    "change_to_ops": "Your re-attempt is already booked, so I have passed your message to our team to check.",
    "handoff": "I could not book this here. I have passed it to our team to check.",
    "with_team": "Our team has your request and will check it.",
    "opt_out": "You will not receive any more messages from us about your deliveries.",
}

_GREETING = {"casual": "Hi,", "formal": "Dear customer,"}


def day_text(day: date) -> str:
    return f"{day:%A} {day.day} {day:%b}"


def join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " or " + items[-1]


def render(template_id: str, *, tone: str = "neutral", **values) -> OutboundMessage:
    for key, value in list(values.items()):
        if isinstance(value, date):
            values[key] = day_text(value)
        elif isinstance(value, Slot):
            values[key] = value.value
        elif isinstance(value, list):
            values[key] = join([day_text(v) if isinstance(v, date) else v.value for v in value]
                               ) if value else ""
    text = EN[template_id].format(greeting=_GREETING.get(tone, "Hello,"), **values)
    return OutboundMessage(text=text, template_id=f"{template_id}.en")
