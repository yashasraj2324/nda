"""Redacts every log record when it is created, so it holds for any handler or
formatter, including ones added later. The JSON formatter in app/main.py also
masks known secrets."""

from __future__ import annotations

import logging
import traceback
from typing import Any

from app.contracts import KnownPII
from app.safety.redact import DefaultRedactor

_redactor = DefaultRedactor()
_STANDARD = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName"}


def _text(value: str) -> str:
    return _redactor.redact(value, KnownPII()).text


def _clean(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, dict):
        return {_text(str(k)): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_clean(v) for v in value]
    if isinstance(value, (int, float)):
        return value if _text(str(value)) == str(value) else "<NUMBER>"
    return _text(str(value))


def _redact_record(record: logging.LogRecord) -> None:
    try:
        message = record.getMessage()
    except Exception:
        message = "<unformattable log message>"
    record.msg, record.args = _text(message), ()
    for key, value in list(vars(record).items()):
        if key not in _STANDARD:
            setattr(record, key, _clean(value))
    if record.exc_info and record.exc_info[0]:
        # Type and frames only: exception messages can carry customer input.
        frames = traceback.extract_tb(record.exc_info[2])
        record.exc_text = "\n".join(
            [record.exc_info[0].__name__, *(f"  {f.filename}:{f.lineno} {f.name}" for f in frames)])
    if record.stack_info:
        record.stack_info = None


def install_log_redaction() -> None:
    """Idempotent. Wraps `Logger.makeRecord`, the one point that sees `extra` too."""
    original = logging.Logger.makeRecord
    if getattr(original, "_redacting", False):
        return

    def make_record(self: logging.Logger, *args: Any, **kwargs: Any) -> logging.LogRecord:
        record = original(self, *args, **kwargs)
        try:
            _redact_record(record)
        except Exception:
            record.msg, record.args = "<redaction failed>", ()
            record.exc_info = record.exc_text = record.stack_info = None
            for key in [k for k in vars(record) if k not in _STANDARD]:
                delattr(record, key)
        return record

    make_record._redacting = True  # type: ignore[attr-defined]
    logging.Logger.makeRecord = make_record  # type: ignore[method-assign]
