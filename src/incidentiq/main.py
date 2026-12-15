import logging
from contextlib import asynccontextmanager
from time import perf_counter
from uuid import uuid4
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from incidentiq.api.routes.evidence import router as evidence_router
from incidentiq.api.routes.incidents import router as incidents_router
from incidentiq.config import get_settings
from incidentiq.observability.context import bind_context
from incidentiq.observability.logging import setup_logging
from incidentiq.observability.tracing import get_tracer
from incidentiq.observability.task_names import (
    TaskRoute,
    UNKNOWN_TASK_NAME,
    emit_task_event,
    get_request_task,
    _exception_status_code,
    _failed_level,
    _request_path,
)

logger = logging.getLogger("incidentiq.api")

@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()

    setup_logging(
        service="api",
        log_dir=settings.log_dir,
        level=settings.log_level,
        max_bytes=settings.log_max_bytes,
        backup_count=settings.log_backup_count,
    )
    
    app.state.tracer = get_tracer()

    logger.info(
        "IncidentIQ API started",
        extra={
            "event": "api_started",
            "outcome": "success",
        },
    )

    yield

    logger.info(
        "IncidentIQ API stopped",
        extra={
            "event": "api_stopped",
            "outcome": "success",
        },
    )

app = FastAPI(
    title="IncidentIQ API", 
    version="0.1.0", 
    lifespan=lifespan,
    )
app.router.route_class = TaskRoute

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Request-ID"],
    expose_headers=["X-Request-ID"],
)

@app.middleware("http")
async def observability_middleware(
    request: Request,
    call_next,
):
    request_id = str(uuid4())
    started = perf_counter()

    request_method = request.method
    request_path = _request_path(request)

    with bind_context(request_id=request_id):
        try:
            response = await call_next(request)

        except Exception as exc:
            duration_ms = int(
                (perf_counter() - started) * 1000
            )

            task_name, route_path = get_request_task(request)
            if not task_name:
                task_name = UNKNOWN_TASK_NAME
            if not route_path:
                route_path = request_path

            status_code = _exception_status_code(exc)

            emit_task_event(
                request,
                event=f"{task_name}.failed",
                message=f"{task_name} failed",
                level=_failed_level(status_code),
                request_method=request_method,
                request_path=route_path,
                status_code=status_code,
                duration_ms=duration_ms,
                outcome="failure",
                error_type=type(exc).__name__,
                exc_info=exc,
            )
            raise

        task_name, route_path = get_request_task(request)
        if not task_name:
            task_name = UNKNOWN_TASK_NAME
        if not route_path:
            route_path = request_path

        try:
            response.headers["X-Request-ID"] = request_id
        except Exception:
            pass

        duration_ms = int(
            (perf_counter() - started) * 1000
        )

        try:
            status_code = int(response.status_code)
        except Exception:
            status_code = None

        common_fields = {
            "request_method": request_method,
            "request_path": route_path,
            "duration_ms": duration_ms,
        }
        if status_code is not None:
            common_fields["status_code"] = status_code

        if status_code is not None and status_code >= 400:
            emit_task_event(
                request,
                event=f"{task_name}.failed",
                message=f"{task_name} failed",
                level=_failed_level(status_code),
                outcome="failure",
                **common_fields,
            )

        elif status_code is None:
            emit_task_event(
                request,
                event=f"{task_name}.failed",
                message=f"{task_name} failed",
                level=logging.ERROR,
                outcome="failure",
                **common_fields,
            )

        else:
            emit_task_event(
                request,
                event=f"{task_name}.completed",
                message=f"{task_name} completed",
                level=logging.INFO,
                outcome="success",
                **common_fields,
            )

        return response

app.include_router(incidents_router, prefix="/api/v1")
app.include_router(evidence_router, prefix="/api/v1")


@app.get("/health/live", tags=["health"])
def health_live() -> dict[str, str]:
    return {"status": "ok"}