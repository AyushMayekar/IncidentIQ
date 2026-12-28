"""Standalone evidence-processing worker.

Run with::

    uv run python -m incidentiq.worker

Each instance of this command is an independent operating-system process that
owns at most one document at a time. The deployment launches three instances,
processing three documents concurrently.

A worker repeatedly:

1. claims a single eligible job from the shared database queue
   (:func:`incidentiq.services.claim_jobs`);
2. processes it through the sequential pipeline
   extraction -> parsing -> normalization -> chunking -> completion
   (:func:`incidentiq.services.run_job`);
3. claims the next job, until shutdown is requested.

Job claiming is atomic and database-backed, so the global limit (3 active
documents) and per-type limit (1) are enforced across processes. A heartbeat
thread keeps the active job's lease alive while long-running stages execute; it
is used exclusively for lease maintenance and never processes documents.

The worker id is ``hostname:pid`` so logs and traces identify exactly which
process handled which document.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import sys
import threading
from uuid import UUID

from incidentiq.observability.context import bind_context
from incidentiq.observability.logging import log_event, setup_logging
from incidentiq.observability.tracing import LangSmithTracer
from incidentiq.config import Settings, get_settings
from incidentiq.database import SessionLocal
from incidentiq.models import EvidenceJob
from incidentiq.services import claim_jobs, recover_stale_jobs, run_job

logger = logging.getLogger("incidentiq.worker")


def _worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def _install_signal_handlers(stop: threading.Event) -> None:
    def handler(signum: int, _frame: object) -> None:
        log_event(
            logger,
            event="worker.shutdown.requested",
            message="Worker shutdown requested",
            worker_id=_worker_id(),
            pid=os.getpid(),
            level=logging.INFO,
            outcome="in_progress",
        )
        stop.set()

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def _process_job(
    job_id: UUID, worker_id: str, settings: Settings, tracer: LangSmithTracer
) -> None:
    """Process one claimed job in this worker process.

    Opens its own session, validates ownership, runs the sequential pipeline
    with a heartbeat thread for lease maintenance, then releases the session.
    """
    with SessionLocal() as db:
        job = db.get(EvidenceJob, job_id)
        if job is None or job.status != "validating":
            return
        if job.worker_id != worker_id:
            # Another process reclaimed this job before this worker started it.
            log_event(
                logger,
                event="evidence.job.lost_ownership",
                message="Job no longer owned by this worker; skipping",
                worker_id=worker_id,
                job_id=str(job_id),
                level=logging.WARNING,
                outcome="failure",
            )
            return

        with bind_context(
            job_id=str(job.id),
            incident_id=str(job.incident_id),
            evidence_id=str(job.evidence_id),
        ):
            try:
                run_job(
                    db,
                    job_id,
                    settings,
                    tracer=tracer,
                    worker_id=worker_id,
                    propagate_errors=True,
                )
            except Exception as exc:
                db.rollback()
                logger.exception(
                    "Evidence worker job crashed",
                    extra={
                        "event": "worker.job.crashed",
                        "worker_id": worker_id,
                        "pid": os.getpid(),
                        "job_id": str(job_id),
                        "incident_id": str(job.incident_id)
                        if job
                        else None,
                        "evidence_id": str(job.evidence_id) if job else None,
                        "attempt": job.attempts if job else None,
                        "error_type": type(exc).__name__,
                        "outcome": "failure",
                    },
                )


def main() -> int:
    settings = get_settings()
    setup_logging(
        service="worker",
        log_dir=settings.log_dir,
        level=settings.log_level,
        max_bytes=settings.log_max_bytes,
        backup_count=settings.log_backup_count,
        log_file=f"worker-{os.getpid()}.jsonl",
    )

    tracer = LangSmithTracer(settings)
    worker_id = _worker_id()

    log_event(
        logger,
        event="worker.started",
        message="IncidentIQ worker started",
        worker_id=worker_id,
        pid=os.getpid(),
        level=logging.INFO,
        outcome="success",
    )

    stop = threading.Event()
    _install_signal_handlers(stop)

    try:
        while not stop.is_set():
            with SessionLocal() as db:
                recovered = recover_stale_jobs(db, settings)
                if recovered:
                    log_event(
                        logger,
                        event="worker.jobs.recovered",
                        message="Stale evidence jobs recovered",
                        worker_id=worker_id,
                        pid=os.getpid(),
                        recovered_count=len(recovered),
                        level=logging.INFO,
                        outcome="success",
                    )
                job_ids = claim_jobs(db, worker_id, settings, limit=1)

            if not job_ids:
                stop.wait(settings.worker_poll_interval_seconds)
                continue

            _process_job(job_ids[0], worker_id, settings, tracer)
    finally:
        with SessionLocal() as db:
            log_event(
                logger,
                event="worker.stopped",
                message="IncidentIQ worker stopped",
                worker_id=worker_id,
                pid=os.getpid(),
                level=logging.INFO,
                outcome="success",
            )
        if tracer.client is not None:
            tracer.client.flush()

    return 0


if __name__ == "__main__":
    sys.exit(main())
