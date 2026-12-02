"""Standalone evidence-processing worker.

Run with::

    uv run python -m incidentiq.worker

Only ONE worker process is supported. The database-backed lease makes a second
process exit instead of competing, so the global (3) and per-type (1) limits
are effective for the whole deployment. Scaling out horizontally would require
moving those limits into cross-process database locks first.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

from incidentiq.observability.context import (
    bind_context,
    submit_with_context,
)
from incidentiq.observability.logging import setup_logging
from incidentiq.observability.tracing import LangSmithTracer
from incidentiq.config import Settings, get_settings
from incidentiq.database import SessionLocal
from incidentiq.models import EvidenceJob
from incidentiq.services import (
    acquire_lease,
    claim_jobs,
    recover_stale_jobs,
    release_lease,
    renew_lease,
    run_job,
)

logger = logging.getLogger("incidentiq.worker")


def _process(job_id: UUID, settings: Settings, tracer: LangSmithTracer) -> None:
    """Each job gets its own session; one failure cannot poison the batch."""
    with SessionLocal() as db:
        job = db.get(EvidenceJob, job_id)

        if job is None or job.status != "validating":
            return

        with bind_context(
            job_id=str(job.id),
            incident_id=str(job.incident_id),
            evidence_id=str(job.evidence_id),
        ):
            try:
                with tracer.operation(
                    name="process_evidence_job",
                    inputs={
                        "job_id": str(job.id),
                        "incident_id": str(job.incident_id),
                        "evidence_id": str(job.evidence_id),
                        "evidence_type": job.evidence_type,
                    },
                    metadata={
                        "attempt": job.attempts,
                        "evidence_type": job.evidence_type,
                    },
                ):
                    run_job(
                        db, 
                        job_id, 
                        settings, 
                        tracer=tracer, 
                        propagate_errors=True,
                        )
            except Exception:  # noqa: BLE001 - the service records safe failures
                db.rollback()
                logger.exception(
                                    "worker job crashed",
                                    extra={
                                        "event": "worker_job_crashed",
                                        "job_id": str(job_id),
                                        "incident_id": str(job.incident_id),
                                        "evidence_id": str(job.evidence_id),
                                        "attempt": job.attempts,
                                        "outcome": "failure",
                                    },
                                )

def _install_signal_handlers(stop: threading.Event) -> None:
    def handler(signum: int, _frame: object) -> None:
        logger.info(
            "shutdown requested",
            extra={
                "event": "worker_shutdown_requested",
                "outcome": "in_progress",
            },
        )
        stop.set()

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def _start_lease_heartbeat(
    owner: str, settings: Settings, stop: threading.Event
) -> threading.Thread:
    """Renew the lease while a long batch is running.

    Without this, a slow batch could outlive ``worker_lease_seconds`` and let a
    second process start. The heartbeat uses its own session and stops with the
    main loop's event.
    """

    def beat() -> None:
        while not stop.wait(max(1, settings.worker_lease_renew_seconds)):
            with SessionLocal() as db:
                if not renew_lease(db, owner, settings):
                    logger.error(
                        "lost the worker lease; stopping",
                        extra={
                            "event": "worker_lease_lost",
                            "outcome": "failure",
                        },
                    )
                    stop.set()
                    return

    thread = threading.Thread(
        target=beat, name="worker-lease-heartbeat", daemon=True
    )
    thread.start()
    return thread


def main() -> int:
    settings = get_settings()
    setup_logging(
        service="worker",
        log_dir=settings.log_dir,
        level=settings.log_level,
        max_bytes=settings.log_max_bytes,
        backup_count=settings.log_backup_count,
    )

    tracer = LangSmithTracer(settings)

    owner = f"{socket.gethostname()}:{os.getpid()}"

    logger.info(
        "starting IncidentIQ worker",
        extra={
            "event": "worker_started",
            "outcome": "success",
        },
    )

    with SessionLocal() as db:
        if not acquire_lease(db, owner, settings):
            logger.error(
                "another worker already holds the lease; exiting",
                extra={
                    "event": "worker_lease_unavailable",
                    "outcome": "failure",
                },
            )
            return 1

    stop = threading.Event()
    _install_signal_handlers(stop)
    _start_lease_heartbeat(owner, settings, stop)

    executor: ThreadPoolExecutor | None = None
    if settings.parser_executor == "thread":
        executor = ThreadPoolExecutor(
            max_workers=max(1, settings.parser_threads),
            thread_name_prefix="evidence-parser",
        )

    try:
        while not stop.is_set():
            with SessionLocal() as db:
                if not renew_lease(db, owner, settings):
                    logger.error(
                        "lost the worker lease; exiting",
                        extra={
                            "event": "worker_lease_lost",
                            "outcome": "failure",
                        },
                    )
                    return 1
                recovered = recover_stale_jobs(db, settings)
                if recovered:
                    logger.warning(
                        "stale jobs recovered",
                        extra={
                            "event": "stale_jobs_recovered",
                            "outcome": "success",
                        },
                    )
                job_ids = claim_jobs(db, settings)

            if not job_ids:
                stop.wait(settings.worker_poll_interval_seconds)
                continue

            if executor is not None:
                futures = []

                for job_id in job_ids:
                    # Carry the job ID into the worker thread.
                    with bind_context(job_id=str(job_id)):
                        future = submit_with_context(
                            executor,
                            _process,
                            job_id,
                            settings,
                            tracer,
                        )
                        futures.append(future)

                for future in futures:
                    future.result()

            else:
                for job_id in job_ids:
                    _process(job_id, settings, tracer)
    finally:
        if executor is not None:
            executor.shutdown(wait=True)
        with SessionLocal() as db:
            release_lease(db, owner)
            logger.info(
            "worker stopped",
            extra={
                "event": "worker_stopped",
                "outcome": "success",
            },
        )
        if tracer.client is not None:
            tracer.client.flush()

    return 0


if __name__ == "__main__":
    sys.exit(main())
