"""Re-attempt date policy: today to today+3 in IST, never Sunday, no elapsed slot."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from app.contracts import IST, DateRef, Slot, today_ist

WINDOW_DAYS = 3
# Assumed cut-offs (docs/architecture.md section 4): the hour IST at which a slot is over.
SLOT_CUTOFF_HOUR = {Slot.MORNING: 12, Slot.AFTERNOON: 16, Slot.EVENING: 20}
_OFFSET = {DateRef.TODAY: 0, DateRef.TOMORROW: 1, DateRef.DAY_AFTER: 2, DateRef.IN_THREE_DAYS: 3}


def resolve(ref: DateRef, weekday: int | None, calendar_day: int | None,
            now: datetime) -> date | None:
    """The calendar date meant, or None if it cannot be inside the window."""
    today = today_ist(now)
    if ref in _OFFSET:
        return today + timedelta(days=_OFFSET[ref])
    if ref is DateRef.WEEKDAY and weekday is not None:
        return today + timedelta(days=(weekday - today.weekday()) % 7)
    if ref is DateRef.CALENDAR and calendar_day is not None:
        for offset in range(WINDOW_DAYS + 1):
            if (today + timedelta(days=offset)).day == calendar_day:
                return today + timedelta(days=offset)
    return None


def open_slots(day: date, now: datetime) -> list[Slot]:
    today = today_ist(now)
    if day.weekday() == 6 or not 0 <= (day - today).days <= WINDOW_DAYS:
        return []
    if day > today:
        return list(Slot)
    hour = now.astimezone(IST).hour
    return [s for s in Slot if hour < SLOT_CUTOFF_HOUR[s]]


def open_days(now: datetime, slot: Slot | None = None) -> list[date]:
    days = [today_ist(now) + timedelta(days=n) for n in range(WINDOW_DAYS + 1)]
    return [d for d in days
            if (slot in open_slots(d, now) if slot else open_slots(d, now))]


def problem(day: date, now: datetime) -> str | None:
    """Why no slot at all can be booked on `day`."""
    if not 0 <= (day - today_ist(now)).days <= WINDOW_DAYS:
        return "out_of_window"
    if day.weekday() == 6:
        return "sunday"
    return None if open_slots(day, now) else "day_over"
