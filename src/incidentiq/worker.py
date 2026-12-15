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
from incidentiq.observability.logging import log_event, setup_logging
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
                    name="evidence.job.process",
                    root=True,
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
            except Exception as exc: 
                db.rollback()
                logger.exception(
                    "Evidence worker job crashed",
                    extra={
                        "event": "worker.job.crashed",
                        "job_id": str(job_id),
                        "incident_id": str(job.incident_id),
                        "evidence_id": str(job.evidence_id),
                        "attempt": job.attempts,
                        "error_type": type(exc).__name__,
                        "outcome": "failure",
                    },
                )

def _install_signal_handlers(stop: threading.Event) -> None:
    def handler(signum: int, _frame: object) -> None:
        log_event(
            logger,
            event="worker.shutdown.requested",
            message="Worker shutdown requested",
            level=logging.INFO,
            outcome="in_progress",
        )
        stop.set()

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)

def _report_lease_lost(
    stop: threading.Event,
    reported: threading.Event,
    lock: threading.Lock,
) -> None:
    with lock:
        if not reported.is_set():
            reported.set()

            log_event(
                logger,
                event="worker.lease.lost",
                message="Worker lost its database lease",
                level=logging.ERROR,
                outcome="failure",
            )

    stop.set()

def _start_lease_heartbeat(
    owner: str,
    settings: Settings,
    stop: threading.Event,
    lease_lost_reported: threading.Event,
    lease_lost_lock: threading.Lock,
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
                    _report_lease_lost(
                        stop,
                        lease_lost_reported,
                        lease_lost_lock,
                    )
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

    log_event(
        logger,
        event="worker.started",
        message="IncidentIQ worker started",
        level=logging.INFO,
        outcome="success",
    )

    with SessionLocal() as db:
        if not acquire_lease(db, owner, settings):
            log_event(
                logger,
                event="worker.lease.unavailable",
                message="Another worker already holds the lease",
                level=logging.ERROR,
                outcome="failure",
            )
            return 1

    stop = threading.Event()
    lease_lost_reported = threading.Event()
    lease_lost_lock = threading.Lock()

    _install_signal_handlers(stop)

    _start_lease_heartbeat(
        owner,
        settings,
        stop,
        lease_lost_reported,
        lease_lost_lock,
    )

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
                    _report_lease_lost(
                        stop,
                        lease_lost_reported,
                        lease_lost_lock,
                    )
                    return 1
                recovered = recover_stale_jobs(db, settings)
                if recovered:
                    log_event(
                        logger,
                        event="worker.jobs.recovered",
                        message="Stale evidence jobs recovered",
                        recovered_count=len(recovered),
                        level=logging.INFO,
                        outcome="success",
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
            log_event(
                logger,
                event="worker.stopped",
                message="IncidentIQ worker stopped",
                level=logging.INFO,
                outcome="success",
            )
        if tracer.client is not None:
            tracer.client.flush()

    return 0


if __name__ == "__main__":
    sys.exit(main())
