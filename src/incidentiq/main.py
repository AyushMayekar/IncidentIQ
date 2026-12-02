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

    request_path = request.url.path
    request_method = request.method

    tracer = request.app.state.tracer

    with bind_context(request_id=request_id):
        try:
            with tracer.operation(
                name="http_request",
                inputs={
                    "request_method": request_method,
                    "request_path": request_path,
                },
                suppress_exception_details=True,
            ):
                response = await call_next(request)

        except Exception:
            duration_ms = int(
                (perf_counter() - started) * 1000
            )

            logger.exception(
                "HTTP request failed",
                extra={
                    "event": "http_request_failed",
                    "request_method": request_method,
                    "request_path": request_path,
                    "status_code": 500,
                    "duration_ms": duration_ms,
                    "outcome": "failure",
                },
            )
            raise

        response.headers["X-Request-ID"] = request_id

        duration_ms = int(
            (perf_counter() - started) * 1000
        )

        logger.info(
            "HTTP request completed",
            extra={
                "event": "http_request_completed",
                "request_method": request_method,
                "request_path": request_path,
                "status_code": response.status_code,
                "duration_ms": duration_ms,
                "outcome": (
                    "success"
                    if response.status_code < 400
                    else "failure"
                ),
            },
        )

        return response

app.include_router(incidents_router, prefix="/api/v1")
app.include_router(evidence_router, prefix="/api/v1")


@app.get("/health/live", tags=["health"])
def health_live() -> dict[str, str]:
    return {"status": "ok"}