import json
import logging

import pytest

from incidentiq.observability.context import bind_context

import math
import sys

from incidentiq.observability.logging import (
    JsonFormatter,
    log_event,
    setup_logging,
    _clean_fields,
)

@pytest.fixture
def log_file(tmp_path):
    root = logging.getLogger()
    saved_level, saved = root.level, root.handlers[:]
    setup_logging(service="test", log_dir=str(tmp_path), level="DEBUG", console=False)
    yield tmp_path / "test.jsonl"
    for h in root.handlers[:]:
        if h not in saved:
            root.removeHandler(h)
            h.close()
    root.setLevel(saved_level)


def read(path):
    for h in logging.getLogger().handlers:
        h.flush()
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_event_fields_and_context(log_file):
    log = logging.getLogger("incidentiq.test")
    with bind_context(request_id="req-1", job_id="job-7"):
        log_event(log, "evidence.job.claimed", "Job claimed", attempt=2, outcome="claimed")
    (rec,) = read(log_file)
    assert rec["event"] == "evidence.job.claimed"
    assert rec["message"] == "Job claimed"
    assert rec["request_id"] == "req-1" and rec["job_id"] == "job-7"
    assert rec["attempt"] == 2 and rec["service"] == "test"
    assert "incident_id" not in rec  # unset context is omitted
    assert {"timestamp", "level", "logger", "process", "thread"} <= rec.keys()


def test_unsafe_fields_dropped_and_reported(log_file):
    log_event(logging.getLogger("t"), "evidence.parsing.completed", raw_content="SECRET", record_count=3,
              request_path={"nested": 1})
    (rec,) = read(log_file)
    assert "SECRET" not in json.dumps(rec)
    assert rec["record_count"] == 3
    assert rec["dropped_fields"] == ["raw_content", "request_path"]


def test_exception_omits_message_by_default(log_file):
    secret = "".join(["hunt", "er2"])  # runtime value; not present as a literal in source
    try:
        raise ValueError(f"password={secret}")
    except ValueError:
        log_event(logging.getLogger("t"), "evidence.processing.failed", level=logging.ERROR, exc_info=True)
    (rec,) = read(log_file)
    assert rec["error_type"] == "ValueError"
    assert "hunter2" not in json.dumps(rec)
    assert "test_logging.py" in rec["error_stack"]


def test_setup_is_idempotent(tmp_path):
    root = logging.getLogger()
    before = len(root.handlers)
    try:
        for _ in range(3):
            setup_logging(service="dup", log_dir=str(tmp_path))
        assert len(root.handlers) == before + 2
    finally:
        for h in root.handlers[:]:
            if getattr(h, "_incidentiq_handler", False):
                root.removeHandler(h)
                h.close()


def test_disabled_level_costs_nothing(log_file):
    logging.getLogger().setLevel(logging.WARNING)
    log_event(logging.getLogger("t"), "x.y.z", level=logging.DEBUG)
    assert read(log_file) == []





def make_record() -> logging.LogRecord:
    return logging.LogRecord(
        name="incidentiq.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Test event",
        args=(),
        exc_info=None,
    )


def test_context_ids_cannot_be_overridden():
    record = make_record()
    record.event = "evidence.job.started"
    record.event_fields = {
        "incident_id": "fake-incident",
        "evidence_id": "fake-evidence",
        "job_id": "fake-job",
        "record_count": 10,
    }

    with bind_context(
        incident_id="real-incident",
        evidence_id="real-evidence",
        job_id="real-job",
    ):
        output = JsonFormatter().format(record)

    data = json.loads(output)

    assert data["incident_id"] == "real-incident"
    assert data["evidence_id"] == "real-evidence"
    assert data["job_id"] == "real-job"
    assert data["record_count"] == 10


def test_unbound_context_ids_can_be_supplied_as_event_fields():
    record = make_record()
    record.event_fields = {
        "incident_id": "event-incident",
    }

    output = JsonFormatter().format(record)
    data = json.loads(output)

    assert data["incident_id"] == "event-incident"


def test_exception_stack_does_not_expose_source_code():
    secret = "SENSITIVE_SOURCE_CODE_MARKER"

    try:
        raise RuntimeError(secret)
    except RuntimeError:
        record = make_record()
        record.exc_info = sys.exc_info()

    output = JsonFormatter().format(record)
    data = json.loads(output)

    assert secret not in output
    assert data["error_type"] == "RuntimeError"
    assert "error_stack" in data
    assert "test_exception_stack_does_not_expose_source_code" in data[
        "error_stack"
    ]
    assert str(__file__) in data["error_stack"]


def test_exception_message_can_be_enabled_explicitly():
    secret = "DEBUG_EXCEPTION_MESSAGE_MARKER"

    try:
        raise RuntimeError(secret)
    except RuntimeError:
        record = make_record()
        record.exc_info = sys.exc_info()

    output = JsonFormatter(
        include_exception_messages=True
    ).format(record)

    data = json.loads(output)

    assert data["error_message"] == secret


def test_non_finite_floats_are_rejected():
    fields, dropped = _clean_fields(
        {
            "duration_ms": math.nan,
            "record_count": math.inf,
            "warning_count": -math.inf,
            "attempt": 2,
        }
    )

    assert fields == {"attempt": 2}
    assert set(dropped) == {
        "duration_ms",
        "record_count",
        "warning_count",
    }


def test_formatter_never_emits_non_standard_json_numbers():
    record = make_record()
    record.event_fields = {
        "duration_ms": math.nan,
        "record_count": 15,
    }

    output = JsonFormatter().format(record)

    # This parser rejects NaN and Infinity by default.
    data = json.loads(
        output,
        parse_constant=lambda value: (_ for _ in ()).throw(
            ValueError(f"Invalid JSON number: {value}")
        ),
    )

    assert "duration_ms" not in data
    assert data["record_count"] == 15
    assert data["dropped_fields"] == ["duration_ms"]
