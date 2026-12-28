"""Add worker ownership to evidence jobs and the chunking stage

Revision ID: 09584fd38e12
Revises: b7c1e4a90d22
Create Date: 2026-12-22 00:00:00.000000

Adds a nullable ``worker_id`` column to ``evidence_jobs`` so each active job has
an identifiable owner (hostname:pid of the worker process), and adds the
``chunking`` status to the job status check constraint so the preparation
pipeline can run extraction -> parsing -> normalizing -> chunking -> completion.

Additive only: no existing table is rewritten or dropped.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "09584fd38e12"
down_revision: str | None = "b7c1e4a90d22"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_STATUSES = (
    "'queued', 'validating', 'extracting', 'parsing', "
    "'normalizing', 'parsed', 'failed'"
)
NEW_STATUSES = (
    "'queued', 'validating', 'extracting', 'parsing', "
    "'normalizing', 'chunking', 'parsed', 'failed'"
)


def upgrade() -> None:
    op.add_column(
        "evidence_jobs", sa.Column("worker_id", sa.String(length=100), nullable=True)
    )
    op.drop_constraint("ck_evidence_jobs_status", "evidence_jobs", type_="check")
    op.create_check_constraint(
        "ck_evidence_jobs_status",
        "evidence_jobs",
        f"status IN ({NEW_STATUSES})",
    )


def downgrade() -> None:
    op.drop_constraint("ck_evidence_jobs_status", "evidence_jobs", type_="check")
    op.create_check_constraint(
        "ck_evidence_jobs_status",
        "evidence_jobs",
        f"status IN ({OLD_STATUSES})",
    )
    op.drop_column("evidence_jobs", "worker_id")
