"""Job claiming, ownership and cross-process concurrency tests.

These tests cover the database-backed job-claiming machinery that replaced the
old singleton worker lease:

* a worker claims exactly one job and stamps it with its ``worker_id``;
* a claimed job is no longer eligible for claiming by another worker;
* the global limit (3) and per-type limit (1) are enforced atomically;
* a job's owning worker is validated before work proceeds;
* heartbeats only succeed for the job's owner;
* stale jobs are requeued or failed and their ownership is cleared.

SQLite is single-writer, so the cross-process ``FOR UPDATE`` mutex is exercised
by PostgreSQL in production. These tests verify the claiming logic and capacity
limits sequentially on SQLite, which is what the test suite runs against.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from incidentiq.config import get_settings
from incidentiq.models import EvidenceJob, EvidenceSource, Incident
from incidentiq.services import (
    ACTIVE_STATUSES,
    claim_jobs,
    recover_stale_jobs,
    run_job,
)
from incidentiq.services.worker_lease import (
    heartbeat_job,
    validate_job_ownership,
)


def make_incident(client: TestClient, title: str = "Checkout failures") -> str:
    response = client.post(
        "/api/v1/incidents",
        json={
            "title": title,
            "description": "p99 latency above threshold",
            "service": "checkout-api",
            "severity": "high",
        },
    )
    assert response.status_code == 201
    return response.json()["id"]


def upload(
    client: TestClient,
    incident_id: str,
    content: bytes = b"2026-11-03T09:14:05Z ERROR [checkout-api] timed out\n",
    filename: str = "app.log",
    evidence_type: str = "application_log",
) -> dict:
    response = client.post(
        f"/api/v1/incidents/{incident_id}/evidence",
        files={"file": (filename, content)},
        data={"evidence_type": evidence_type},
    )
    assert response.status_code == 201, response.text
    return response.json()


def uid(value: str) -> object:
    from uuid import UUID

    return value if isinstance(value, UUID) else UUID(value)


def job_for(db: Session, evidence_id: str) -> EvidenceJob | None:
    return db.scalar(select(EvidenceJob).where(EvidenceJob.evidence_id == uid(evidence_id)))


def claim_one(db: Session, worker_id: str = "worker-a") -> list:
    return claim_jobs(db, worker_id, limit=1)


def job_id_for(db: Session, evidence_id: str):
    job = job_for(db, evidence_id)
    assert job is not None
    return job.id


def test_claim_stamps_worker_id_and_marks_job_validating(
    client: TestClient, db_session: Session
) -> None:
    incident_id = make_incident(client)
    body = upload(client, incident_id)

    claimed = claim_one(db_session, "worker-a")
    assert claimed == [job_id_for(db_session, body["id"])]

    job = job_for(db_session, body["id"])
    assert job.status == "validating"
    assert job.worker_id == "worker-a"
    assert job.attempts == 1
    assert job.heartbeat_at is not None
    assert job.claimed_at is not None

    evidence = db_session.get(EvidenceSource, uid(body["id"]))
    assert evidence.parse_status == "validating"


def test_claimed_job_is_not_claimable_by_another_worker(
    client: TestClient, db_session: Session
) -> None:
    incident_id = make_incident(client)
    body = upload(client, incident_id)

    assert claim_one(db_session, "worker-a") == [job_id_for(db_session, body["id"])]
    # The same job is no longer queued, so a second worker cannot claim it.
    assert claim_one(db_session, "worker-b") == []


def test_global_limit_is_enforced(client: TestClient, db_session: Session) -> None:
    settings = get_settings()
    incident_id = make_incident(client)
    # Five jobs of five *different* types: per-type limit (1) allows each, but
    # the global cap of three stops after three claims.
    types = [
        "application_log",
        "metrics",
        "infrastructure_log",
        "trace",
        "deployment_event",
    ]
    for number, evidence_type in enumerate(types):
        upload(
            client,
            incident_id,
            content=f"2026-11-03T09:14:05Z INFO [checkout-api] {number}\n".encode(),
            filename=f"file-{number}.log",
            evidence_type=evidence_type,
        )

    first = claim_one(db_session, "worker-a")
    second = claim_one(db_session, "worker-b")
    third = claim_one(db_session, "worker-c")
    assert len(first) == 1 and len(second) == 1 and len(third) == 1
    # Global cap of three reached: a fourth worker claims nothing.
    assert claim_one(db_session, "worker-d") == []
    # Exactly three jobs are active across the deployment.
    active = db_session.scalar(
        select(func.count()).select_from(EvidenceJob).where(
            EvidenceJob.status.in_(ACTIVE_STATUSES)
        )
    )
    assert active == 3


def test_per_type_limit_is_enforced(client: TestClient, db_session: Session) -> None:
    settings = get_settings()
    incident_id = make_incident(client)
    upload(
        client,
        incident_id,
        content=b"2026-11-03T09:14:05Z INFO [checkout-api] a1\n",
        filename="a1.log",
    )
    upload(
        client,
        incident_id,
        content=b"2026-11-03T09:14:05Z INFO [checkout-api] a2\n",
        filename="a2.log",
    )

    # Both are application_log; the per-type limit of one allows only one claim.
    claimed = claim_one(db_session, "worker-a")
    assert len(claimed) == 1
    assert claim_one(db_session, "worker-b") == []

    # Once the claimed job completes, another same-type job can be claimed.
    job = db_session.get(EvidenceJob, claimed[0])
    job.status = "parsed"
    db_session.commit()
    again = claim_one(db_session, "worker-b")
    assert len(again) == 1


def test_validate_job_ownership(client: TestClient, db_session: Session) -> None:
    incident_id = make_incident(client)
    body = upload(client, incident_id)
    claim_one(db_session, "worker-a")

    job = job_for(db_session, body["id"])
    assert validate_job_ownership(db_session, job.id, "worker-a") is True
    assert validate_job_ownership(db_session, job.id, "worker-b") is False
    assert validate_job_ownership(db_session, job.id, None) is True  # legacy calls

    # Unknown job.
    assert validate_job_ownership(db_session, uuid4(), "worker-a") is False


def test_heartbeat_only_updates_for_owner(client: TestClient, db_session: Session) -> None:
    incident_id = make_incident(client)
    body = upload(client, incident_id)
    claim_one(db_session, "worker-a")

    job = job_for(db_session, body["id"])
    original = job.heartbeat_at

    assert heartbeat_job(db_session, job.id, "worker-a") is True
    refreshed = db_session.get(EvidenceJob, job.id).heartbeat_at
    # Normalise timezone awareness for comparison (SQLite strips tz info).
    def _naive(dt):
        return dt.replace(tzinfo=None) if dt and dt.tzinfo else dt

    assert _naive(refreshed) >= _naive(original)

    # A different worker cannot heartbeat a job it does not own.
    assert heartbeat_job(db_session, job.id, "worker-b") is False


def test_recover_stale_job_clears_ownership(client: TestClient, db_session: Session) -> None:
    incident_id = make_incident(client)
    body = upload(client, incident_id)
    claim_one(db_session, "worker-a")

    job = job_for(db_session, body["id"])
    job.status = "parsing"
    job.attempts = 1
    job.heartbeat_at = datetime.now(timezone.utc) - timedelta(
        seconds=get_settings().worker_stale_after_seconds + 60
    )
    db_session.commit()

    recovered = recover_stale_jobs(db_session, get_settings())
    assert recovered == [job.id]

    job = job_for(db_session, body["id"])
    assert job.status == "queued"
    assert job.worker_id is None
    assert job.claimed_at is None
    assert job.heartbeat_at is None


def test_run_job_requires_ownership(client: TestClient, db_session: Session) -> None:
    incident_id = make_incident(client)
    body = upload(client, incident_id)
    claim_one(db_session, "worker-a")
    job_id = job_id_for(db_session, body["id"])

    # A different worker must not process a job it does not own.
    run_job(db_session, job_id, worker_id="worker-b")
    job = job_for(db_session, body["id"])
    assert job.status == "validating"  # untouched

    # The owner can process it to completion.
    run_job(db_session, job_id, worker_id="worker-a")
    assert job_for(db_session, body["id"]).status == "parsed"


def test_run_job_processes_to_completion(client: TestClient, db_session: Session) -> None:
    incident_id = make_incident(client)
    body = upload(client, incident_id)
    claim_one(db_session, "worker-a")
    job_id = job_id_for(db_session, body["id"])
    run_job(db_session, job_id, worker_id="worker-a")

    job = job_for(db_session, body["id"])
    assert job.status == "parsed"
    assert job.records_parsed == 1
    assert job.worker_id == "worker-a"
    assert job.completed_at is not None
