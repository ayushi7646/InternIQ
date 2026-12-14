import logging
import re
import sys
from contextvars import ContextVar
from typing import Any

import structlog

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE_CANDIDATE = re.compile(r"(?<![\w-])\+?\(?\d[\d\s().-]{6,}\d(?![\w-])")
_SKIP_KEYS = {"timestamp", "level", "event", "request_id"}


def _mask_phone(match: re.Match[str]) -> str:
    # Phone numbers have 10-15 digits; dates ("2025-2026", "2026-12-09") and years have fewer.
    digits = sum(ch.isdigit() for ch in match.group(0))
    return "[PHONE]" if 10 <= digits <= 15 else match.group(0)


def mask_phones(text: str) -> str:
    return _PHONE_CANDIDATE.sub(_mask_phone, text)


def redact(text: str) -> str:
    """Mask emails and phone numbers so candidate PII never reaches the logs."""
    return mask_phones(_EMAIL.sub("[EMAIL]", text))


def _redact_processor(_: Any, __: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    for key, value in event_dict.items():
        if isinstance(value, str) and key not in _SKIP_KEYS:
            event_dict[key] = redact(value)
    return event_dict


def _add_request_id(_: Any, __: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    rid = request_id_var.get()
    if rid and "request_id" not in event_dict:
        event_dict["request_id"] = rid
    return event_dict


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=level)
    # Third-party libraries log plain text; keep only their warnings so stdout stays JSON.
    for noisy in ("httpx", "httpx2", "httpcore", "google_genai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            _add_request_id,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.format_exc_info,
            _redact_processor,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelName(level)),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)
