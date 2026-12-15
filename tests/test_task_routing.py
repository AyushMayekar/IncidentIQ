from __future__ import annotations

import logging
import pathlib
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException, Request, Response, APIRouter
from fastapi.responses import Response as FastAPIResponse
from fastapi.testclient import TestClient

from incidentiq.observability.task_names import TaskRoute, emit_task_event


class FakeOperation:
    def __init__(self, name: str, inputs: dict, root: bool) -> None:
        self.name = name
        self.inputs = inputs
        self.root = root
        self.outputs: dict[str, Any] = {}
        self.failed_with: str | None = None
        self.exit_exception: type[BaseException] | None = None

    def __enter__(self) -> FakeOperation:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.exit_exception = exc_type
        return False

    def set_outputs(self, **outputs: Any) -> None:
        self.outputs.update(outputs)

    def set_metadata(self, **metadata: Any) -> None:
        pass

    def fail(self, error_type: str = "HandledFailure") -> None:
        self.failed_with = error_type


class FakeTracer:
    def __init__(self, *, fail_to_start: bool = False) -> None:
        self.operations: list[FakeOperation] = []
        self.fail_to_start = fail_to_start

    def operation(
        self,
        name: str,
        *,
        inputs: dict | None = None,
        metadata: dict | None = None,
        root: bool = False,
        **kwargs: Any,
    ) -> FakeOperation:
        if self.fail_to_start:
            raise RuntimeError("tracing unavailable")

        operation = FakeOperation(name, inputs or {}, root)
        self.operations.append(operation)
        return operation


def make_app(*, tracer: FakeTracer | None = None) -> tuple[FastAPI, FakeTracer]:
    app = FastAPI()
    app.router.route_class = TaskRoute
    app.state.tracer = tracer or FakeTracer()
    return app, app.state.tracer


def task_records(caplog: pytest.LogCaptureFixture, event: str | None = None):
    records = [record for record in caplog.records if record.name == "incidentiq.routing"]
    if event is not None:
        records = [record for record in records if record.event == event]
    return records


def test_nested_routers_resolve_concrete_names_and_use_one_task_root(caplog) -> None:
    caplog.set_level(logging.INFO)
    app, tracer = make_app()

    nested = APIRouter(route_class=TaskRoute)

    @nested.post("")
    def create_incident() -> dict[str, bool]:
        return {"ok": True}

    api = APIRouter(prefix="/incidents", route_class=TaskRoute)
    api.include_router(nested, prefix="/nested")

    app.include_router(api, prefix="/api/v1")

    response = TestClient(app, raise_server_exceptions=True).post(
        "/api/v1/incidents/nested"
    )

    assert response.status_code == 200
    assert len(tracer.operations) == 1
    operation = tracer.operations[0]
    assert operation.name == "incident.create"
    assert operation.root is True
    assert operation.inputs["request_method"] == "POST"
    assert operation.inputs["request_path"].endswith("/api/v1/incidents/nested")

    (event,) = task_records(caplog, "incident.create.completed")
    assert event.message == "incident.create completed"
    assert event.event_fields["status_code"] == 200
    assert event.event_fields["outcome"] == "success"
    assert not task_records(caplog, "incident.create.failed")


def test_application_level_health_route_is_registered(caplog) -> None:
    caplog.set_level(logging.INFO)
    app, tracer = make_app()

    @app.get("/health/live", tags=["health"])
    def health_live() -> dict[str, str]:
        return {"status": "ok"}

    response = TestClient(app, raise_server_exceptions=True).get("/health/live")

    assert response.status_code == 200
    assert [operation.name for operation in tracer.operations] == ["health.check"]
    assert len(task_records(caplog, "health.check.completed")) == 1


def test_handled_http_exception_emits_failed_with_actual_status(caplog) -> None:
    caplog.set_level(logging.INFO)
    app, _ = make_app()

    @app.post("/api/v1/incidents")
    def create_incident() -> None:
        raise HTTPException(status_code=409, detail="not exposed as event field")

    response = TestClient(app, raise_server_exceptions=True).post("/api/v1/incidents")

    assert response.status_code == 409
    (failed,) = task_records(caplog, "incident.create.failed")
    assert failed.event_fields["status_code"] == 409
    assert failed.event_fields["error_type"] == "HTTPException"
    assert failed.event_fields["outcome"] == "failure"
    assert failed.event_fields["request_method"] == "POST"
    assert failed.event_fields["request_path"].endswith("/api/v1/incidents")
    assert not task_records(caplog, "incident.create.completed")


def test_validation_failure_emits_failed_with_422(caplog) -> None:
    caplog.set_level(logging.INFO)
    app, _ = make_app()

    @app.get("/api/v1/incidents/{incident_id}")
    def get_incident(incident_id: int) -> dict[str, int]:
        return {"incident_id": incident_id}

    response = TestClient(app, raise_server_exceptions=True).get(
        "/api/v1/incidents/not-an-integer"
    )

    assert response.status_code == 422
    (failed,) = task_records(caplog, "incident.get.failed")
    assert failed.event_fields["status_code"] == 422
    assert failed.event_fields["error_type"] == "RequestValidationError"
    assert not task_records(caplog, "incident.get.completed")


def test_unhandled_error_emits_failed_and_original_exception_is_unchanged(caplog) -> None:
    caplog.set_level(logging.INFO)
    app, _ = make_app()
    original = RuntimeError("original application error")

    @app.get("/api/v1/incidents/{incident_id}")
    def get_incident(incident_id: str) -> dict[str, str]:
        raise original

    with pytest.raises(RuntimeError) as caught:
        TestClient(app, raise_server_exceptions=True).get("/api/v1/incidents/123")

    assert caught.value is original
    (failed,) = task_records(caplog, "incident.get.failed")
    assert failed.event_fields["status_code"] == 500
    assert failed.event_fields["error_type"] == "RuntimeError"
    assert failed.exc_info is not None
    assert failed.exc_info[1] is original
    assert not task_records(caplog, "incident.get.completed")


def test_returned_500_response_emits_failed_not_completed(caplog) -> None:
    caplog.set_level(logging.INFO)
    app, _ = make_app()

    @app.delete("/api/v1/incidents/{incident_id}", status_code=204)
    def delete_incident(incident_id: str) -> Response:
        return FastAPIResponse(status_code=500)

    response = TestClient(app, raise_server_exceptions=True).delete(
        "/api/v1/incidents/123"
    )

    assert response.status_code == 500
    (failed,) = task_records(caplog, "incident.delete.failed")
    assert failed.event_fields["status_code"] == 500
    assert failed.event_fields["error_type"] == "ReturnedErrorResponse"
    assert not task_records(caplog, "incident.delete.completed")


def test_returned_handled_error_response_emits_failed(caplog) -> None:
    caplog.set_level(logging.INFO)
    app, _ = make_app()

    @app.get("/api/v1/incidents/{incident_id}")
    def get_incident(incident_id: str) -> Response:
        return FastAPIResponse(status_code=404)

    response = TestClient(app, raise_server_exceptions=True).get(
        "/api/v1/incidents/123"
    )

    assert response.status_code == 404
    (failed,) = task_records(caplog, "incident.get.failed")
    assert failed.event_fields["status_code"] == 404
    assert not task_records(caplog, "incident.get.completed")


def test_duplicate_task_completed_instrumentation_is_suppressed(caplog) -> None:
    caplog.set_level(logging.INFO)
    app, tracer = make_app()

    @app.post("/api/v1/incidents")
    def create_incident(request: Request) -> dict[str, bool]:
        emit_task_event(
            request,
            event="incident.create.completed",
            message="incident.create completed",
            level=logging.INFO,
            outcome="success",
        )
        return {"ok": True}

    response = TestClient(app, raise_server_exceptions=True).post("/api/v1/incidents")

    assert response.status_code == 200
    assert len(tracer.operations) == 1
    assert len(task_records(caplog, "incident.create.completed")) == 1


def test_duplicate_task_failed_instrumentation_is_suppressed(caplog, monkeypatch) -> None:
    caplog.set_level(logging.INFO)
    app, _ = make_app()
    original = RuntimeError("boom")

    @app.post("/api/v1/incidents")
    def create_incident(request: Request) -> None:
        emit_task_event(
            request,
            event="incident.create.failed",
            message="incident.create failed",
            level=logging.ERROR,
            outcome="failure",
        )
        raise original

    with pytest.raises(RuntimeError) as caught:
        TestClient(app, raise_server_exceptions=True).post("/api/v1/incidents")

    assert caught.value is original
    assert len(task_records(caplog, "incident.create.failed")) == 1


def test_tracing_start_failure_does_not_break_operation(caplog) -> None:
    caplog.set_level(logging.INFO)
    app, _ = make_app(tracer=FakeTracer(fail_to_start=True))

    @app.get("/health/live")
    def health_live() -> dict[str, str]:
        return {"status": "ok"}

    response = TestClient(app, raise_server_exceptions=True).get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert len(task_records(caplog, "health.check.completed")) == 1


def test_logging_failure_does_not_break_operation_or_app_exception(monkeypatch) -> None:
    app, _ = make_app()

    def broken_logging(*args, **kwargs) -> None:
        raise RuntimeError("logging unavailable")

    monkeypatch.setattr(
        "incidentiq.observability.task_names.log_event",
        broken_logging,
    )

    @app.get("/ok")
    def ok() -> dict[str, bool]:
        return {"ok": True}

    original = ValueError("original app error")

    @app.get("/app-error")
    def app_error() -> None:
        raise original

    client = TestClient(app, raise_server_exceptions=True)
    response = client.get("/ok")
    assert response.status_code == 200

    with pytest.raises(ValueError) as caught:
        client.get("/app-error")
    assert caught.value is original


def test_route_name_resolution_failure_falls_back_without_breaking(monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO)
    app, _ = make_app()

    @app.get("/health/live")
    def health_live() -> dict[str, bool]:
        return {"ok": True}

    def broken_task_name(method: str, route_name: str | None) -> str:
        raise RuntimeError("name resolution failed")

    monkeypatch.setattr("incidentiq.observability.task_names._task_name", broken_task_name)

    response = TestClient(app, raise_server_exceptions=True).get("/health/live")
    assert response.status_code == 200


def test_all_log_event_calls_match_signature_without_argument_conflicts() -> None:
    import ast

    parameters = ["logger", "event", "message", "level", "exc_info"]
    conflicts: list[str] = []

    for path in pathlib.Path("src").rglob("*.py"):
        if "__pycache__" in str(path):
            continue

        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue

            function = node.func
            name = (
                function.id
                if isinstance(function, ast.Name)
                else function.attr if isinstance(function, ast.Attribute) else ""
            )
            if name != "log_event":
                continue

            positional = len(node.args)
            keywords = {keyword.arg for keyword in node.keywords if keyword.arg}
            for index, parameter in enumerate(parameters):
                if index < positional and parameter in keywords:
                    conflicts.append(f"{path}:{node.lineno}: {parameter}")

    assert conflicts == []


def test_stale_job_failed_event_uses_event_and_keyword_level_signature() -> None:
    source = pathlib.Path("src/incidentiq/services/evidence_processing.py").read_text()
    marker = 'message="Stale evidence job exhausted its retry attempts",'
    start = source.index(marker)
    block = source[start - 300 : start + 500]

    assert 'event="evidence.job.failed",' in block
    assert "level=logging.ERROR," in block
    assert "\n                logging.ERROR,\n                event=" not in block
