"""Evidence processing: queue, claim, parse, persist.

Design notes
------------
* One document per worker process, one worker process per document. Three
  worker processes run concurrently; each claims exactly one job at a time.
* Claiming is atomic and database-backed. The ``worker_lease`` row is locked
  with ``SELECT ... FOR UPDATE`` while capacity is checked and a job is claimed
  (:func:`claim_jobs`), so the global limit (3) and per-type limit (1) are
  enforced across independent processes. ``SELECT ... FOR UPDATE SKIP LOCKED``
  on PostgreSQL prevents two processes from claiming the same job.
* Parsed rows and the ``parsed`` transition share one transaction: a crash can
  never expose a partially written result.
* Only a *completed* run with a matching content hash, parser version and row
  count may skip parsing. Failed or interrupted jobs never qualify.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from time import perf_counter
from uuid import UUID, uuid4
from contextlib import nullcontext

from sqlalchemy import delete, func, insert, or_, select
from sqlalchemy.orm import Session

from incidentiq.config import Settings, get_settings
from incidentiq.database import SessionLocal
from incidentiq.observability.context import bind_context
from incidentiq.observability.tracing import LangSmithTracer
from incidentiq.observability.logging import log_event
from incidentiq.models import (
    EvidenceJob,
    EvidenceSource,
    ParsedEvidenceRecord,
)
from incidentiq.parsers import require_parser
from incidentiq.services.worker_lease import (
    claim_mutex,
    heartbeat_job,
    validate_job_ownership,
)

logger = logging.getLogger("incidentiq.processing")

PROCESSING_STATUSES = (
    "queued",
    "validating",
    "extracting",
    "parsing",
    "normalizing",
    "chunking",
    "parsed",
    "failed",
)
ACTIVE_STATUSES = ("validating", "extracting", "parsing", "normalizing", "chunking")
TERMINAL_STATUSES = ("parsed", "failed")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def enqueue_job(
    db: Session, evidence: EvidenceSource, settings: Settings | None = None
) -> EvidenceJob:
    """Create the durable job for a just-uploaded evidence row.

    The caller commits evidence + job together, which is what makes uploads
    atomic.
    """
    settings = settings or get_settings()
    now = utcnow()
    job = EvidenceJob(
        id=uuid4(),
        evidence_id=evidence.id,
        incident_id=evidence.incident_id,
        evidence_type=evidence.evidence_type or "",
        status="queued",
        attempts=0,
        max_attempts=settings.worker_max_attempts,
        records_parsed=0,
        created_at=now,
        updated_at=now,
    )
    evidence.parse_status = "queued"
    db.add(job)
    return job


def claim_jobs(
    db: Session,
    worker_id: str,
    settings: Settings | None = None,
    limit: int | None = None,
) -> list[UUID]:
    """Atomically claim up to ``limit`` jobs, enforcing the concurrency caps.

    Claiming is serialised on the worker_lease mutex so independent processes
    cannot exceed the global / per-type limits. Each claimed job is stamped with
    ``worker_id`` so it has an identifiable owner. Returns claimed job ids.
    """
    settings = settings or get_settings()
    limit = max(1, int(limit or 1))

    claimed: list[UUID] = []
    claimed_details: list[dict] = []

    with claim_mutex(db):
        active_rows = db.execute(
            select(EvidenceJob.evidence_type, func.count())
            .where(EvidenceJob.status.in_(ACTIVE_STATUSES))
            .group_by(EvidenceJob.evidence_type)
        ).all()
        per_type = {evidence_type: count for evidence_type, count in active_rows}
        active_total = sum(per_type.values())

        statement = (
            select(EvidenceJob)
            .where(EvidenceJob.status == "queued")
            .order_by(EvidenceJob.created_at.asc(), EvidenceJob.id.asc())
        )
        if db.bind is not None and db.bind.dialect.name == "postgresql":
            statement = statement.with_for_update(skip_locked=True)

        candidates = list(db.scalars(statement).all())
        if not candidates:
            return []

        now = utcnow()
        for job in candidates:
            if len(claimed) >= limit:
                break
            if active_total >= settings.worker_max_files_global:
                break
            if per_type.get(job.evidence_type, 0) >= settings.worker_max_files_per_type:
                continue

            job.status = "validating"
            job.attempts += 1
            job.claimed_at = now
            job.heartbeat_at = now
            job.started_at = job.started_at or now
            job.worker_id = worker_id
            job.updated_at = now
            evidence = db.get(EvidenceSource, job.evidence_id)
            if evidence is not None:
                evidence.parse_status = "validating"

            per_type[job.evidence_type] = per_type.get(job.evidence_type, 0) + 1
            active_total += 1
            claimed.append(job.id)
            claimed_details.append(
                {
                    "job_id": str(job.id),
                    "incident_id": str(job.incident_id),
                    "evidence_id": str(job.evidence_id),
                    "evidence_type": job.evidence_type,
                    "worker_id": worker_id,
                    "attempt": job.attempts,
                }
            )

        db.commit()

    for details in claimed_details:
        log_event(
            logger,
            event="evidence.job.claimed",
            message="Evidence processing job claimed",
            **details,
            level=logging.INFO,
            outcome="success",
        )
    return claimed


def _heartbeat_loop(
    job_id: UUID,
    worker_id: str,
    settings: Settings,
    stop: threading.Event,
) -> None:
    """Periodically refresh the job heartbeat while it is being processed.

    This thread is used exclusively for lease maintenance. It never processes
    documents and never holds a transaction open across stage work.
    """
    while not stop.wait(settings.worker_heartbeat_seconds):
        with SessionLocal() as db:
            if not heartbeat_job(db, job_id, worker_id, settings):
                # This worker no longer owns the job (it was reclaimed).
                return


def _stage(
    db: Session, job: EvidenceJob, evidence: EvidenceSource | None, status: str
) -> None:
    now = utcnow()
    job.status = status
    job.heartbeat_at = now
    job.updated_at = now
    if evidence is not None:
        evidence.parse_status = status
    db.commit()
    db.refresh(job)
    log_event(
        logger,
        event=f"evidence.job.{status}.started",
        message=f"Evidence processing entered {status} stage",
        worker_id=job.worker_id,
        job_id=str(job.id),
        incident_id=str(job.incident_id),
        evidence_id=str(job.evidence_id),
        evidence_type=job.evidence_type,
        attempt=job.attempts,
        stage=status,
        level=logging.INFO,
        outcome="in_progress",
    )


def _record_count(db: Session, evidence_id: UUID) -> int:
    return (
        db.scalar(
            select(func.count())
            .select_from(ParsedEvidenceRecord)
            .where(ParsedEvidenceRecord.evidence_id == evidence_id)
        )
        or 0
    )


def _finish(
    db: Session,
    job: EvidenceJob,
    evidence: EvidenceSource,
    *,
    records: list,
    duration_ms: int,
    parser_version: str,
    batch_size: int,
    chunk_count: int | None = None,
) -> None:
    """Replace derived rows and mark the job parsed in one transaction."""
    db.execute(
        delete(ParsedEvidenceRecord).where(
            ParsedEvidenceRecord.evidence_id == evidence.id
        )
    )

    rows: list[dict] = []
    now = utcnow()
    for record in records:
        rows.append(
            {
                "id": uuid4(),
                "record_id": record.record_id,
                "incident_id": evidence.incident_id,
                "evidence_id": evidence.id,
                "evidence_type": record.evidence_type,
                "record_type": record.record_type,
                "record_index": record.source.record_index,
                "content": record.content,
                "timestamp_start": record.timestamp_start,
                "timestamp_end": record.timestamp_end,
                "attributes": record.attributes,
                "source": record.source.model_dump(),
                "parser_name": record.parser_name,
                "parser_version": record.parser_version,
                "created_at": now,
            }
        )

    chunk_size = max(1, batch_size)
    for start in range(0, len(rows), chunk_size):
        db.execute(insert(ParsedEvidenceRecord), rows[start : start + chunk_size])

    job.status = "parsed"
    job.records_parsed = len(rows)
    job.processing_duration_ms = duration_ms
    job.completed_at = now
    job.completed_content_hash = evidence.content_hash
    job.completed_parser_version = parser_version
    job.heartbeat_at = now
    job.updated_at = now
    job.error_code = None
    job.error_message = None
    evidence.parse_status = "parsed"
    db.commit()
    db.refresh(job)

    log_event(
        logger,
        event="evidence.job.completed",
        message="Evidence processing completed",
        worker_id=job.worker_id,
        job_id=str(job.id),
        incident_id=str(evidence.incident_id),
        evidence_id=str(evidence.id),
        evidence_type=job.evidence_type,
        parser_version=parser_version,
        record_count=len(rows),
        chunk_count=chunk_count if chunk_count is not None else 0,
        duration_ms=duration_ms,
        attempt=job.attempts,
        level=logging.INFO,
        outcome="success",
    )


def _fail(
    db: Session,
    job_id: UUID,
    code: str,
    message: str,
    *,
    error_type: str | None = None,
    emit_event: bool = True,
    worker_id: str | None = None,
) -> None:
    """Record a safe, human-readable failure. Stack traces never reach the API."""
    job = db.get(EvidenceJob, job_id)
    if job is None:
        return
    if worker_id is not None and job.worker_id != worker_id:
        # This worker no longer owns the job; do not overwrite another worker's
        # result after the job has been reclaimed.
        return
    evidence = db.get(EvidenceSource, job.evidence_id)
    now = utcnow()
    job.status = "failed"
    job.error_code = code
    job.error_message = message[:1000]
    job.completed_at = now
    job.heartbeat_at = now
    job.updated_at = now
    # A failed run can never satisfy the skip signature, and any rows from an
    # earlier attempt must not masquerade as the result of this attempt.
    job.completed_content_hash = None
    job.completed_parser_version = None
    job.records_parsed = 0
    job.worker_id = None
    db.execute(
        delete(ParsedEvidenceRecord).where(
            ParsedEvidenceRecord.evidence_id == job.evidence_id
        )
    )
    if evidence is not None:
        evidence.parse_status = "failed"
    db.commit()
    if emit_event:
        log_event(
            logger,
            event="evidence.job.failed",
            message="Evidence processing failed",
            worker_id=job.worker_id,
            job_id=str(job.id),
            incident_id=str(job.incident_id),
            evidence_id=str(job.evidence_id),
            evidence_type=job.evidence_type,
            attempt=job.attempts,
            error_code=code,
            error_type=error_type,
            level=logging.WARNING,
            outcome="failure",
        )


def _can_skip(
    db: Session,
    job: EvidenceJob,
    evidence: EvidenceSource,
    version: str,
    settings: Settings,
) -> bool:
    """A verified, completed result is the *only* thing that may skip parsing."""
    if not settings.parser_skip_unchanged:
        return False
    return (
        job.completed_at is not None
        and job.error_code is None
        and job.completed_content_hash == evidence.content_hash
        and job.completed_parser_version == version
        and job.records_parsed == _record_count(db, evidence.id)
    )


def run_job(
    db: Session,
    job_id: UUID,
    settings: Settings | None = None,
    *,
    tracer: LangSmithTracer | None = None,
    worker_id: str | None = None,
    propagate_errors: bool = False,
) -> None:
    """Process one claimed job through the sequential preparation pipeline.

    Pipeline: Extraction -> Parsing -> Normalization -> Chunking -> Completion.

    Safe to call again; work is idempotent. A heartbeat thread keeps the job's
    lease alive while long-running stages execute, and ownership is validated
    before results are persisted so a stale worker cannot overwrite a job that
    has been reclaimed by another process.
    """
    settings = settings or get_settings()
    job = db.get(EvidenceJob, job_id)
    if job is None or job.status != "validating":
        return

    if not validate_job_ownership(db, job_id, worker_id):
        return

    evidence = db.get(EvidenceSource, job.evidence_id)
    if evidence is None:
        _fail(
            db,
            job_id,
            "evidence_missing",
            "The evidence file no longer exists.",
            error_type="EvidenceSourceMissing",
            worker_id=worker_id,
        )
        if propagate_errors:
            raise RuntimeError("Evidence source missing.")
        return

    started = perf_counter()
    stop_heartbeat = threading.Event()
    heartbeat_thread = threading.Thread(
        target=_heartbeat_loop,
        args=(job_id, worker_id or "", settings, stop_heartbeat),
        name="evidence-job-heartbeat",
        daemon=True,
    )
    heartbeat_thread.start()

    try:
        with bind_context(
            job_id=str(job.id),
            incident_id=str(job.incident_id),
            evidence_id=str(evidence.id),
        ):
            parser = require_parser(job.evidence_type)

            _stage(db, job, evidence, "extracting")
            extraction_span = (
                tracer.operation(
                    name="evidence.extract",
                    inputs={
                        "job_id": str(job.id),
                        "evidence_id": str(evidence.id),
                        "evidence_type": job.evidence_type,
                    },
                )
                if tracer is not None
                else nullcontext()
            )

            with extraction_span:
                text = evidence.raw_content or ""
            if not text.strip():
                _finish(
                    db,
                    job,
                    evidence,
                    records=[],
                    duration_ms=0,
                    parser_version=parser.version,
                    batch_size=settings.parser_batch_size,
                    chunk_count=0,
                )
                log_event(
                    logger,
                    event="evidence.job.skipped",
                    message="Evidence processing skipped because content is empty",
                    worker_id=worker_id,
                    job_id=str(job.id),
                    incident_id=str(job.incident_id),
                    evidence_id=str(evidence.id),
                    record_count=0,
                    skip_reason="empty_content",
                    level=logging.INFO,
                    outcome="skipped",
                )
                return

            if _can_skip(db, job, evidence, parser.version, settings):
                duration_ms = int((perf_counter() - started) * 1000)
                job.processing_duration_ms = duration_ms
                job.completed_at = utcnow()
                job.heartbeat_at = job.completed_at
                job.status = "parsed"
                evidence.parse_status = "parsed"
                db.commit()
                log_event(
                    logger,
                    event="evidence.job.skipped",
                    message="Evidence processing skipped because the existing result is unchanged",
                    worker_id=worker_id,
                    job_id=str(job.id),
                    incident_id=str(job.incident_id),
                    evidence_id=str(evidence.id),
                    record_count=job.records_parsed,
                    duration_ms=duration_ms,
                    skip_reason="unchanged_result",
                    level=logging.INFO,
                    outcome="skipped",
                )
                return

            _stage(db, job, evidence, "parsing")
            parse_span = (
                tracer.operation(
                    name="evidence.parse",
                    inputs={
                        "job_id": str(job.id),
                        "evidence_id": str(evidence.id),
                        "evidence_type": job.evidence_type,
                    },
                    metadata={
                        "parser_name": parser.name,
                        "parser_version": parser.version,
                    },
                )
                if tracer is not None
                else nullcontext()
            )

            with parse_span:
                result = parser.parse(text, evidence.source_name)
            records = result.records

            if len(records) > settings.parser_max_records:
                records = records[: settings.parser_max_records]
                logger.warning(
                    "parser record cap reached",
                    extra={
                        "event": "parser_record_cap_reached",
                        "job_id": str(job.id),
                        "evidence_id": str(evidence.id),
                        "record_count": len(records),
                        "outcome": "limited",
                    },
                )

            _stage(db, job, evidence, "normalizing")
            duration_ms = int((perf_counter() - started) * 1000)

            # Chunking: divide the prepared records into chunks for persistence,
            # preserving record order and source provenance.
            chunk_size = max(1, settings.parser_batch_size)
            chunks = [
                records[i : i + chunk_size]
                for i in range(0, len(records), chunk_size)
            ]
            chunk_count = len(chunks) if records else 0
            _stage(db, job, evidence, "chunking")

            persistence_span = (
                tracer.operation(
                    name="evidence.persist",
                    inputs={
                        "job_id": str(job.id),
                        "evidence_id": str(evidence.id),
                        "record_count": len(records),
                    },
                    metadata={
                        "parser_name": parser.name,
                        "parser_version": parser.version,
                    },
                )
                if tracer is not None
                else nullcontext()
            )

            with persistence_span:
                _finish(
                    db,
                    job,
                    evidence,
                    records=records,
                    duration_ms=duration_ms,
                    parser_version=parser.version,
                    batch_size=chunk_size,
                    chunk_count=chunk_count,
                )

            log_event(
                logger,
                event="evidence.job.completed",
                message="Evidence processing completed",
                worker_id=worker_id,
                job_id=str(job.id),
                incident_id=str(evidence.incident_id),
                evidence_id=str(evidence.id),
                evidence_type=job.evidence_type,
                parser_name=parser.name,
                parser_version=parser.version,
                record_count=len(records),
                chunk_count=chunk_count,
                duration_ms=duration_ms,
                warning_count=len(result.warnings),
                attempt=job.attempts,
                level=logging.INFO,
                outcome="success",
            )
    except KeyError as exc:
        db.rollback()
        _fail(
            db,
            job_id,
            "unsupported_type",
            "No parser is available for this evidence type.",
            error_type=type(exc).__name__,
            worker_id=worker_id,
        )
        if propagate_errors:
            raise
    except Exception as exc:
        db.rollback()
        logger.exception(
            "Evidence processing raised an unexpected exception",
            extra={
                "event": "evidence.job.failed",
                "job_id": str(job_id),
                "evidence_id": str(job.evidence_id) if job else None,
                "incident_id": str(job.incident_id) if job else None,
                "error_code": "processing_error",
                "error_type": type(exc).__name__,
                "outcome": "failure",
            },
        )
        _fail(
            db,
            job_id,
            "processing_error",
            "Evidence could not be processed. Retry the file or check its contents.",
            error_type=type(exc).__name__,
            emit_event=False,
            worker_id=worker_id,
        )
        if propagate_errors:
            raise
    finally:
        stop_heartbeat.set()
        heartbeat_thread.join(timeout=5)


def recover_stale_jobs(
    db: Session, settings: Settings | None = None
) -> list[UUID]:
    """Requeue jobs whose worker stopped heartbeating, or fail them out."""
    settings = settings or get_settings()
    cutoff = utcnow() - timedelta(seconds=settings.worker_stale_after_seconds)
    statement = select(EvidenceJob).where(
        EvidenceJob.status.in_(ACTIVE_STATUSES),
        or_(
            EvidenceJob.heartbeat_at < cutoff,
            (
                EvidenceJob.heartbeat_at.is_(None)
                & (EvidenceJob.claimed_at < cutoff)
            ),
        ),
    )
    stale = list(db.scalars(statement).all())
    recovered: list[UUID] = []
    for job in stale:
        evidence = db.get(EvidenceSource, job.evidence_id)
        if job.attempts >= job.max_attempts:
            job.status = "failed"
            job.error_code = "stale_timeout"
            job.error_message = (
                "Processing stopped unexpectedly and could not be recovered."
            )
            job.completed_at = utcnow()
            job.worker_id = None
            if evidence is not None:
                evidence.parse_status = "failed"
            log_event(
                logger,
                event="evidence.job.failed",
                message="Stale evidence job exhausted its retry attempts",
                worker_id=job.worker_id,
                level=logging.ERROR,
                job_id=str(job.id),
                incident_id=str(job.incident_id),
                evidence_id=str(job.evidence_id),
                evidence_type=job.evidence_type,
                attempt=job.attempts,
                error_code="stale_timeout",
                error_type="StaleJobTimeout",
                outcome="failure",
            )
        else:
            job.status = "queued"
            job.claimed_at = None
            job.heartbeat_at = None
            job.worker_id = None
            log_event(
                logger,
                event="evidence.job.requeued",
                message="Stale evidence job requeued for processing",
                worker_id=job.worker_id,
                level=logging.WARNING,
                job_id=str(job.id),
                incident_id=str(job.incident_id),
                evidence_id=str(job.evidence_id),
                evidence_type=job.evidence_type,
                attempt=job.attempts,
                outcome="requeued",
            )
            if evidence is not None:
                evidence.parse_status = "queued"
            recovered.append(job.id)
        job.updated_at = utcnow()
    db.commit()
    return recovered


def retry_job(db: Session, evidence: EvidenceSource) -> EvidenceJob | None:
    """Idempotently requeue a failed (or legacy) evidence file.

    Locking the job row serialises retry against claiming and deletion.
    """
    statement = (
        select(EvidenceJob)
        .where(EvidenceJob.evidence_id == evidence.id)
        .with_for_update()
    )
    if db.bind is not None and db.bind.dialect.name != "postgresql":
        statement = select(EvidenceJob).where(EvidenceJob.evidence_id == evidence.id)
    job = db.scalar(statement)
    if job is None:
        if not evidence.evidence_type:
            return None
        job = enqueue_job(db, evidence)
        db.commit()
        db.refresh(job)
        return job

    if job.status in ACTIVE_STATUSES or job.status == "queued":
        return job  # already in flight: retry is idempotent
    if job.status == "parsed":
        return None  # nothing to retry; caller answers 409

    job.status = "queued"
    job.attempts = 0
    job.error_code = None
    job.error_message = None
    job.claimed_at = None
    job.heartbeat_at = None
    job.worker_id = None
    job.completed_at = None
    job.completed_content_hash = None
    job.completed_parser_version = None
    job.updated_at = utcnow()
    evidence.parse_status = "queued"
    db.commit()
    db.refresh(job)
    return job
