"""Per-job ownership and the cross-process claiming mutex.

The ``worker_lease`` table now serves as a lightweight claiming mutex: its single
row (id = 1) is locked with ``SELECT ... FOR UPDATE`` while a worker checks the
global / per-type capacity and claims a job. This serialises the short claim
transaction so the concurrency limits are never exceeded, even when several
worker processes claim simultaneously.

Each claimed job also records its owning worker (``EvidenceJob.worker_id``,
``hostname:pid``). Heartbeats and ownership checks use that column, so:

* a crashed worker's job can be reclaimed once its heartbeat goes stale;
* a worker that loses ownership cannot overwrite a newer worker's results.

This replaces the old singleton worker lease that allowed only one worker
process per database. Multiple worker processes can now run concurrently.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from incidentiq.config import Settings, get_settings
from incidentiq.models import EvidenceJob, WorkerLease


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_row(db: Session) -> WorkerLease:
    lease = db.get(WorkerLease, 1)
    if lease is None:
        lease = WorkerLease(id=1)
        db.add(lease)
        db.flush()
    return lease


@contextmanager
def claim_mutex(db: Session):
    """Serialise job claiming across worker processes.

    Locks the single worker_lease row so only one worker can check capacity and
    claim a job at a time. The lock is held for the brief claim transaction and
    released on commit or rollback.

    PostgreSQL honours ``FOR UPDATE``; SQLite is single-writer in the test
    suite, so the lock is a no-op there.
    """
    _ensure_row(db)
    statement = select(WorkerLease).where(WorkerLease.id == 1)
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        statement = statement.with_for_update()
    db.execute(statement)
    yield


def heartbeat_job(
    db: Session,
    job_id,
    worker_id: str,
    settings: Settings | None = None,
) -> bool:
    """Refresh ``heartbeat_at`` for a job only if ``worker_id`` still owns it.

    Returns True when the heartbeat was applied, False when the job is no longer
    owned by this worker (it was reclaimed after a crash or stall).
    """
    settings = settings or get_settings()
    now = _now()
    result = db.execute(
        update(EvidenceJob)
        .where(
            EvidenceJob.id == job_id,
            EvidenceJob.worker_id == worker_id,
        )
        .values(heartbeat_at=now, updated_at=now)
    )
    db.commit()
    return (result.rowcount or 0) == 1


def validate_job_ownership(
    db: Session,
    job_id,
    worker_id: str | None,
) -> bool:
    """Return True if ``worker_id`` still owns a live lease on the job.

    When ``worker_id`` is ``None`` (direct or legacy calls), ownership is not
    enforced so existing callers keep working.
    """
    if worker_id is None:
        return True
    job = db.get(EvidenceJob, job_id)
    if job is None or job.worker_id != worker_id:
        return False
    return True
