import json
import logging
from concurrent.futures import ThreadPoolExecutor

import pytest

from incidentiq.config import Settings
from incidentiq.observability.context import (
    bind_context,
    get_context,
    submit_with_context,
)
from incidentiq.observability.logging import (
    JsonFormatter,
    SAFE_EXTRA_FIELDS,
)
from incidentiq.observability.tracing import LangSmithTracer


def test_context_is_bound_and_restored():
    assert get_context()["job_id"] is None

    with bind_context(job_id="job-1"):
        assert get_context()["job_id"] == "job-1"

        with bind_context(job_id="job-2"):
            assert get_context()["job_id"] == "job-2"

        assert get_context()["job_id"] == "job-1"

    assert get_context()["job_id"] is None


def test_context_is_propagated_to_thread():
    with ThreadPoolExecutor(max_workers=1) as executor:
        with bind_context(job_id="job-123"):
            future = submit_with_context(
                executor,
                get_context,
            )

        result = future.result()

    assert result["job_id"] == "job-123"
    assert get_context()["job_id"] is None


def test_json_formatter_only_includes_safe_extra_fields():
    record = logging.LogRecord(
        name="incidentiq.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=10,
        msg="test event",
        args=(),
        exc_info=None,
    )

    record.event = "test_event"
    record.job_id = "job-123"
    record.secret = "must-not-appear"

    formatted = JsonFormatter().format(record)
    data = json.loads(formatted)

    assert data["message"] == "test event"
    assert data["event"] == "test_event"
    assert data["job_id"] == "job-123"

    assert "secret" not in data

    structured_fields = set(data) - {
        "timestamp",
        "level",
        "logger",
        "message",
        "process",
        "thread",
        "request_id",
        "trace_id",
        "incident_id",
        "evidence_id",
        "job_id",
    }

    assert structured_fields <= SAFE_EXTRA_FIELDS


def test_tracer_does_not_create_client_when_disabled():
    settings = Settings(
        database_url="sqlite://",
        langsmith_tracing=False,
    )

    tracer = LangSmithTracer(settings)

    assert tracer.enabled is False
    assert tracer.client is None

    with tracer.operation(
        name="test_operation",
        inputs={"job_id": "job-123"},
    ):
        result = "operation completed"

    assert result == "operation completed"


def test_tracer_requires_key_when_enabled():
    settings = Settings(
        database_url="sqlite://",
        langsmith_tracing=True,
        langsmith_api_key=None,
    )

    with pytest.raises(ValueError, match="LANGSMITH_API_KEY"):
        LangSmithTracer(settings)