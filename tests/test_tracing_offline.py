
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
import requests

from incidentiq.observability.context import bind_context, get_context
from incidentiq.observability.tracing import (
    LangSmithTracer,
    Operation,
    UnsafeTraceDataError,
    _build_client,
    _sanitize_fields,
    SAFE_INPUT_FIELDS,
)


class FakeSession(requests.Session):
    """Capture outgoing LangSmith HTTP requests for offline tests."""

    def __init__(self):
        super().__init__()
        self.calls = []

    def request(self, method, url, *args, **kwargs):
        body = kwargs.get("data")

        if isinstance(body, (bytes, str)):
            try:
                body = json.loads(body)
            except (ValueError, TypeError):
                pass

        self.calls.append((method, url, body))

        response = requests.Response()
        response.status_code = 200
        response._content = b"{}"
        return response


def settings(**overrides):
    base = {
        "langsmith_tracing": True,
        "langsmith_api_key": "k",
        "langsmith_endpoint": "http://localhost:9",
        "langsmith_agent_id": "incidentiq",
        "langsmith_agent_environment": "local",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def captured_payload(session):
    """Serialize captured requests for privacy assertions."""
    return json.dumps(session.calls, default=str)


@pytest.fixture
def tracer():
    session = FakeSession()

    client = _build_client(
        "k",
        "http://localhost:9",
        session=session,
        auto_batch_tracing=False,
    )

    instance = LangSmithTracer(settings(), client=client)
    instance.session = session
    return instance


def test_disabled_is_noop_and_propagates_exceptions():
    instance = LangSmithTracer(
        settings(langsmith_tracing=False)
    )

    with instance.operation(
        "evidence.parse",
        inputs={"job_id": "j"},
    ) as op:
        assert not op.active
        op.set_outputs(record_count=1)

    original = KeyError("original error")

    with pytest.raises(KeyError) as exc_info:
        with instance.operation("evidence.parse"):
            raise original

    assert exc_info.value is original


def test_sanitize_strict_and_lenient():
    with pytest.raises(UnsafeTraceDataError):
        _sanitize_fields(
            {"raw": "x"},
            SAFE_INPUT_FIELDS,
            "input",
        )

    with pytest.raises(UnsafeTraceDataError):
        _sanitize_fields(
            {"job_id": "x" * 501},
            SAFE_INPUT_FIELDS,
            "input",
        )

    with pytest.raises(UnsafeTraceDataError):
        _sanitize_fields(
            {"job_id": ["a"]},
            SAFE_INPUT_FIELDS,
            "input",
        )

    with pytest.raises(UnsafeTraceDataError):
        _sanitize_fields(
            {"attempt": float("nan")},
            SAFE_INPUT_FIELDS,
            "input",
        )

    assert _sanitize_fields(
        {
            "raw": "x",
            "job_id": "j",
            "attempt": None,
        },
        SAFE_INPUT_FIELDS,
        "input",
        strict=False,
    ) == {"job_id": "j"}


def test_bad_config_fails_fast():
    with pytest.raises(ValueError):
        LangSmithTracer(settings(langsmith_api_key=None))

    with pytest.raises(ValueError):
        LangSmithTracer(
            settings(langsmith_agent_environment=None)
        )


def test_nested_spans_error_safety_and_context(tracer):
    secret = "db-password-super-secret"
    original = RuntimeError(f"database password={secret}")

    with bind_context(request_id="req-1", job_id="job-1"):
        with pytest.raises(RuntimeError) as exc_info:
            with tracer.operation(
                "evidence.process",
                root=True,
                metadata={"job_id": "spoofed"},
            ) as root:

                assert get_context()["trace_id"] == str(root.run_id)

                with tracer.operation(
                    "evidence.parse",
                    inputs={"evidence_type": "log"},
                ) as child:
                    child.set_outputs(record_count=5)

                with tracer.operation("evidence.persist"):
                    raise original

        assert exc_info.value is original
        assert get_context()["trace_id"] is None

    tracer.flush()

    blob = captured_payload(tracer.session)

    assert secret not in blob
    assert "database password" not in blob
    assert "RuntimeError" in blob
    assert "spoofed" not in blob

    assert "incidentiq" in blob
    assert "local" in blob
    assert "project_name" not in blob or '"project_name": null' in blob


def test_production_sanitization_while_tracing_is_enabled(tracer):
    secret = "production-sensitive-payload"

    production_tracer = LangSmithTracer(
        settings(langsmith_agent_environment="production"),
        client=tracer._client,
    )

    assert production_tracer.enabled
    assert production_tracer.strict is False

    with production_tracer.operation(
        "evidence.parse",
        inputs={
            "job_id": "job-production",
            "raw_content": secret,
        },
    ) as op:
        op.set_outputs(
            payload=secret,
            record_count=2,
        )

    production_tracer.flush()

    blob = captured_payload(tracer.session)

    assert secret not in blob
    assert "job-production" in blob
    assert "record_count" in blob


def test_operation_finish_is_idempotent():
    run = SimpleNamespace(
        id=uuid4(),
        end=Mock(),
        add_metadata=Mock(),
    )

    instance = LangSmithTracer(
        settings(langsmith_tracing=False)
    )

    op = Operation(instance, "evidence.parse", run)

    op._finish(None)
    op._finish(None)

    run.end.assert_called_once()
    assert op.active is False


def test_handled_failure_sets_safe_error_type(tracer):
    with tracer.operation("evidence.parse") as op:
        op.fail("ParserFailure")
        op.set_outputs(record_count=0)

    tracer.flush()

    blob = captured_payload(tracer.session)

    assert "ParserFailure" in blob
    assert "failed" in blob


def test_handled_failure_rejects_arbitrary_text(tracer):
    with tracer.operation("evidence.parse") as op:
        with pytest.raises(UnsafeTraceDataError):
            op.fail("password=secret")


def test_context_metadata_overrides_caller_metadata(tracer):
    with bind_context(job_id="real-job"):
        with tracer.operation(
            "evidence.parse",
            metadata={"job_id": "fake-job"},
        ):
            pass

    tracer.flush()

    blob = captured_payload(tracer.session)

    assert "real-job" in blob
    assert "fake-job" not in blob
