import json
import logging
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from incidentiq.observability.context import get_context


SAFE_EXTRA_FIELDS = {
    "event",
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
}


class JsonFormatter(logging.Formatter):
    """Convert each log record into a JSON object."""

    def format(self, record: logging.LogRecord) -> str:
        log_data = {
            "timestamp": datetime.fromtimestamp(
                record.created, timezone.utc
            ).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "process": record.process,
            "thread": record.thread,
            **get_context(),
        }

        for field in SAFE_EXTRA_FIELDS:
            if hasattr(record, field):
                log_data[field] = getattr(record, field)

        if record.exc_info:
            log_data["exception"] = self.formatException(
                record.exc_info
            )

        return json.dumps(log_data, default=str)


def setup_logging(
    service: str = "api",
    log_dir: str = "logs",
    level: str = "INFO",
    max_bytes: int = 10_485_760,
    backup_count: int = 5,
) -> None:
    """Configure console and rotating file logging."""

    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger()
    logger.setLevel(level.upper())

    # Remove handlers previously created by this setup.
    for handler in logger.handlers[:]:
        if getattr(handler, "_incidentiq_handler", False):
            logger.removeHandler(handler)
            handler.close()

    formatter = JsonFormatter()

    # Console output.
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    console_handler._incidentiq_handler = True
    logger.addHandler(console_handler)

    # File output.
    file_handler = RotatingFileHandler(
        log_path / f"{service}.jsonl",
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )

    file_handler.setFormatter(formatter)
    file_handler._incidentiq_handler = True
    logger.addHandler(file_handler)