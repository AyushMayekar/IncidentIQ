from __future__ import annotations

import logging
from contextlib import contextmanager
from time import perf_counter
from typing import Any, Iterator

from fastapi import Request
from fastapi.routing import APIRoute

try:
    from fastapi.exceptions import RequestValidationError
except ImportError:  # pragma: no cover - FastAPI exposes this in supported versions
    RequestValidationError = None  # type: ignore[assignment]

from incidentiq.observability.logging import log_event

TASK_NAMES = {
    ("POST", "create_incident"): "incident.create",
    ("GET", "list_incidents"): "incident.list",
    ("GET", "get_incident"): "incident.get",
    ("PATCH", "update_incident"): "incident.update",
    ("DELETE", "delete_incident"): "incident.delete",

    ("POST", "upload_evidence"): "evidence.upload",
    ("GET", "list_evidence"): "evidence.list",
    ("GET", "get_evidence_content"): "evidence.content.get",
    ("DELETE", "delete_evidence"): "evidence.delete",
    ("POST", "retry_evidence"): "evidence.retry",

    ("GET", "health_live"): "health.check",
}

UNKNOWN_TASK_NAME = "http.request"
_TASK_EVENTS_KEY = "incidentiq.task_events"

logger = logging.getLogger("incidentiq.routing")


def _task_name(method: str, route_name: str | None) -> str:
    """Resolve a concrete route name without touching router internals."""
    try:
        if not method or not route_name:
            return UNKNOWN_TASK_NAME

        return TASK_NAMES.get(
            (method.upper(), route_name),
            UNKNOWN_TASK_NAME,
        )
    except Exception:
        return UNKNOWN_TASK_NAME


def _request_method(request: Request) -> str:
    try:
        return request.method
    except Exception:
        return ""


def _request_path(request: Request) -> str:
    try:
        return request.url.path
    except Exception:
        return ""


def _duration_ms(started: float) -> int:
    return int((perf_counter() - started) * 1000)


def _failed_level(status_code: int) -> int:
    return logging.WARNING if status_code < 500 else logging.ERROR


def _exception_status_code(exc: BaseException) -> int:
    """Best-effort status for failed-event enrichment; never affects re-raise."""
    try:
        value = getattr(exc, "status_code", None)
        if (
            isinstance(value, int)
            and not isinstance(value, bool)
            and 100 <= value <= 599
        ):
            return value
    except Exception:
        pass

    if RequestValidationError is not None and isinstance(
        exc, RequestValidationError
    ):
        return 422

    return 500


def emit_task_event(
    request: Request,
    event: str,
    message: str,
    *,
    level: int = logging.INFO,
    exc_info: BaseException | bool | None = None,
    **fields: Any,
) -> None:
    """Emit one task event, suppressing instrumentation failure and duplicates."""
    try:
        emitted = request.scope.get(_TASK_EVENTS_KEY)
        if not isinstance(emitted, set):
            emitted = set()
            request.scope[_TASK_EVENTS_KEY] = emitted
    except Exception:
        emitted = None

    if emitted is not None and event in emitted:
        return

    try:
        log_event(
            logger,
            event=event,
            message=message,
            level=level,
            exc_info=exc_info,
            **fields,
        )
    except Exception:
        return

    if emitted is not None:
        emitted.add(event)


def _safe_op(op: Any, name: str, **fields: Any) -> None:
    if op is None:
        return

    try:
        getattr(op, name)(**fields)
    except Exception:
        pass


@contextmanager
def _safe_operation(
    request: Request,
    task_name: str,
) -> Iterator[Any]:
    """Open a task span if possible; observability failure must not block work."""
    cm: Any = None
    entered = False
    op: Any = None

    try:
        tracer = request.app.state.tracer
        cm = tracer.operation(
            name=task_name,
            inputs={
                "request_method": _request_method(request),
                "request_path": _request_path(request),
            },
            root=True,
        )
        op = cm.__enter__()
        entered = True
    except Exception:
        op = None

    try:
        yield op
    except BaseException as exc:
        if entered and cm is not None:
            _safe_op(
                op,
                "set_outputs",
                outcome="failed",
                error_type=type(exc).__name__,
                status_code=_exception_status_code(exc),
            )
            try:
                cm.__exit__(type(exc), exc, exc.__traceback__)
            except Exception:
                pass
        raise
    else:
        if entered and cm is not None:
            try:
                cm.__exit__(None, None, None)
            except Exception:
                pass


def get_request_task(request: Request) -> tuple[str, str]:
    """Return per-task name + requested path from FastAPI's concrete route."""
    fallback_path = _request_path(request)

    try:
        route = request.scope.get("route")
        route_name = getattr(route, "name", None)
        task_name = _task_name(
            _request_method(request),
            route_name if isinstance(route_name, str) else None,
        )
        return task_name, _request_path(request) or fallback_path
    except Exception:
        return UNKNOWN_TASK_NAME, fallback_path


class TaskRoute(APIRoute):
    """Instrument matched FastAPI routes with one task-specific root span."""

    def get_route_handler(self):
        original_handler = super().get_route_handler()
        route_name = self.name

        async def dispatch(request: Request):
            try:
                task_name = _task_name(_request_method(request), route_name)
            except Exception:
                task_name = UNKNOWN_TASK_NAME

            started = perf_counter()
            request_method = _request_method(request)
            request_path = _request_path(request)
            completed_event = f"{task_name}.completed"
            failed_event = f"{task_name}.failed"

            with _safe_operation(request, task_name) as op:
                try:
                    response = await original_handler(request)
                except BaseException as exc:
                    failed_status = _exception_status_code(exc)
                    emit_task_event(
                        request,
                        failed_event,
                        f"{task_name} failed",
                        level=_failed_level(failed_status),
                        request_method=request_method,
                        request_path=request_path,
                        status_code=failed_status,
                        duration_ms=_duration_ms(started),
                        outcome="failure",
                        error_type=type(exc).__name__,
                        exc_info=exc,
                    )
                    raise

                try:
                    status_code = int(response.status_code)
                except Exception:
                    status_code = None

                response_failed = status_code is not None and status_code >= 400

                if response_failed:
                    assert status_code is not None
                    emit_task_event(
                        request,
                        failed_event,
                        f"{task_name} failed",
                        level=_failed_level(status_code),
                        request_method=request_method,
                        request_path=request_path,
                        status_code=status_code,
                        duration_ms=_duration_ms(started),
                        outcome="failure",
                        error_type="ReturnedErrorResponse",
                    )
                    _safe_op(op, "set_outputs", outcome="failed", status_code=status_code)
                    _safe_op(op, "fail", error_type="ReturnedErrorResponse")
                else:
                    fields: dict[str, Any] = {
                        "request_method": request_method,
                        "request_path": request_path,
                        "duration_ms": _duration_ms(started),
                        "outcome": "success",
                    }
                    if status_code is not None:
                        fields["status_code"] = status_code
                        _safe_op(
                            op,
                            "set_outputs",
                            outcome="success",
                            status_code=status_code,
                        )

                    emit_task_event(
                        request,
                        completed_event,
                        f"{task_name} completed",
                        level=logging.INFO,
                        **fields,
                    )

                return response

        return dispatch
