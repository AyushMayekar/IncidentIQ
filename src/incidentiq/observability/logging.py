
"""Structured JSON Lines logging for IncidentIQ.

Application code emits events with ``log_event``; this module stays generic
and knows nothing about specific events. Naming convention for events:
``<domain>.<subject>.<outcome>`` e.g. ``evidence.job.claimed``.

Safety model
------------
* Only fields in ``SAFE_EXTRA_FIELDS`` are written; others are dropped.
* Field values must be scalars; strings are truncated.
* Context IDs are authoritative and cannot be overridden by event fields.
* Exception messages are omitted by default.
* Exception stack frames contain file, line and function only, never source
  code lines.
* Non-finite floats (NaN and Infinity) are rejected.
* Never put raw evidence, request bodies or credentials into ``message``.
"""

from __future__ import annotations

import json
import logging
import math
import traceback
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import TracebackType
from typing import Any

from incidentiq.observability.context import get_context

SAFE_EXTRA_FIELDS = frozenset(
    {
        "incident_id",
        "evidence_id",
        "job_id",
        "evidence_type",
        "parser_name",
        "parser_version",
        "record_count",
        "duration_ms",
        "attempt",
        "outcome",
        "warning_count",
        "chunk_count",
        "chunker_version",
        "request_method",
        "request_path",
        "status_code",
        "error_type",
        "error_code",
        "stage",
        "skip_reason",
        "recovered_count",
        "worker_id",
        "pid",
    }
)

MAX_FIELD_CHARS = 500
MAX_MESSAGE_CHARS = 2_000
MAX_STACK_CHARS = 4_000

_HANDLER_MARKER = "_incidentiq_handler"

DEFAULT_QUIET_LOGGERS: dict[str, int] = {
    "sqlalchemy.engine": logging.WARNING,
    "httpx": logging.WARNING,
    "httpcore": logging.WARNING,
    "urllib3": logging.WARNING,
    "langsmith": logging.WARNING,
    "uvicorn.access": logging.WARNING,
}

_RESERVED = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime"}
assert not (SAFE_EXTRA_FIELDS & _RESERVED), (
    "SAFE_EXTRA_FIELDS collides with LogRecord"
)

_SCALARS = (str, int, float, bool)


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _clean_fields(
    fields: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Keep allowlisted, scalar, finite, non-null fields."""
    clean: dict[str, Any] = {}
    dropped: list[str] = []

    for name, value in fields.items():
        if (
            name not in SAFE_EXTRA_FIELDS
            or not isinstance(value, (*_SCALARS, type(None)))
        ):
            dropped.append(name)
            continue

        if isinstance(value, float) and not math.isfinite(value):
            dropped.append(name)
            continue

        if value is not None:
            clean[name] = (
                _truncate(value, MAX_FIELD_CHARS)
                if isinstance(value, str)
                else value
            )

    return clean, dropped


def _exception_fields(
    exc_info: tuple[type[BaseException], BaseException, TracebackType | None],
    include_message: bool,
) -> dict[str, Any]:
    """Return safe exception information without source-code lines."""
    exc_type, exc_value, tb = exc_info

    module = exc_type.__module__
    name = (
        exc_type.__qualname__
        if module == "builtins"
        else f"{module}.{exc_type.__qualname__}"
    )

    data: dict[str, Any] = {"error_type": name}

    if tb is not None:
        frames = traceback.extract_tb(tb)

        # Deliberately do not use FrameSummary.format() or format_tb().
        # Those can include source-code lines.
        safe_frames = [
            f"{frame.filename}:{frame.lineno} in {frame.name}"
            for frame in frames
        ]

        data["error_stack"] = _truncate(
            "\n".join(safe_frames),
            MAX_STACK_CHARS,
        )

    if include_message:
        data["error_message"] = _truncate(
            str(exc_value),
            MAX_FIELD_CHARS,
        )

    return data


class JsonFormatter(logging.Formatter):
    """Render each record as one JSON object."""

    def __init__(
        self,
        service: str = "api",
        include_exception_messages: bool = False,
    ) -> None:
        super().__init__()
        self.service = service
        self.include_exception_messages = include_exception_messages

    def format(self, record: logging.LogRecord) -> str:
        data: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(
                record.created,
                timezone.utc,
            ).isoformat(),
            "level": record.levelname,
            "logger": record.name,
        }

        event = getattr(record, "event", None)
        if event:
            data["event"] = str(event)

        data["message"] = _truncate(
            record.getMessage(),
            MAX_MESSAGE_CHARS,
        )
        data["service"] = self.service
        data["process"] = record.process
        data["thread"] = record.thread

        # Collect legacy extra fields and log_event fields.
        raw = {
            name: record.__dict__[name]
            for name in SAFE_EXTRA_FIELDS
            if name in record.__dict__
        }
        raw.update(getattr(record, "event_fields", None) or {})

        fields, dropped = _clean_fields(raw)

        # Event fields are added first.
        data.update(fields)

        # Actual execution context is authoritative.
        # A caller cannot spoof incident_id, evidence_id or job_id.
        data.update(get_context(include_none=False))

        dropped.extend(
            getattr(record, "dropped_fields", None) or []
        )

        if dropped:
            data["dropped_fields"] = sorted(set(dropped))

        if record.exc_info and record.exc_info[0] is not None:
            data.update(
                _exception_fields(
                    record.exc_info,  # type: ignore[arg-type]
                    self.include_exception_messages,
                )
            )

        # Never emit non-standard JSON values such as NaN or Infinity.
        return json.dumps(data, default=str, allow_nan=False)


def log_event(
    logger: logging.Logger,
    event: str,
    message: str | None = None,
    *,
    level: int = logging.INFO,
    exc_info: bool | BaseException | None = None,
    **fields: Any,
) -> None:
    """Emit one structured event."""
    if not logger.isEnabledFor(level):
        return

    clean, dropped = _clean_fields(fields)

    extra: dict[str, Any] = {
        "event": event,
        "event_fields": clean,
    }

    if dropped:
        extra["dropped_fields"] = dropped

    logger.log(
        level,
        message or event.replace(".", " ").replace("_", " "),
        exc_info=exc_info,
        extra=extra,
        stacklevel=2,
    )


def setup_logging(
    service: str = "api",
    log_dir: str = "logs",
    level: str = "INFO",
    max_bytes: int = 10_485_760,
    backup_count: int = 5,
    *,
    console: bool = True,
    include_exception_messages: bool = False,
    quiet_loggers: dict[str, int] | None = None,
    log_file: str | None = None,
) -> None:
    """Configure console + rotating JSONL file logging.

    Safe to call repeatedly: handlers from a previous call are replaced,
    never duplicated. Use one service name per process because
    RotatingFileHandler is not safe for several processes sharing a file.

    When ``log_file`` is given, all processes write to that per-process file
    instead of ``{service}.jsonl`` so independent worker processes never share
    a rotating file handler.
    """
    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(level.upper())

    for handler in root.handlers[:]:
        if getattr(handler, _HANDLER_MARKER, False):
            root.removeHandler(handler)
            handler.close()

    formatter = JsonFormatter(
        service=service,
        include_exception_messages=include_exception_messages,
    )

    handlers: list[logging.Handler] = []

    if console:
        handlers.append(logging.StreamHandler())

    file_name = log_file or f"{service}.jsonl"
    handlers.append(
        RotatingFileHandler(
            log_path / file_name,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
    )

    for handler in handlers:
        handler.setFormatter(formatter)
        setattr(handler, _HANDLER_MARKER, True)
        root.addHandler(handler)

    configured_quiet_loggers = (
        DEFAULT_QUIET_LOGGERS
        if quiet_loggers is None
        else quiet_loggers
    )

    for name, logger_level in configured_quiet_loggers.items():
        logging.getLogger(name).setLevel(logger_level)
