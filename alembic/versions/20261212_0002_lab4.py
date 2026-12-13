"""Добавить историю попыток и решения преподавателей ЛР 4.

Revision ID: 20261212_0002
Revises: 20261212_0001
Create Date: 2026-12-12
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261212_0002"
down_revision: str | None = "20261212_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "analysis_attempts",
        sa.Column("job_id", sa.String(), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("started_at", sa.String(), nullable=False),
        sa.Column("finished_at", sa.String(), nullable=True),
        sa.Column("duration_ms", sa.Float(), nullable=True),
        sa.Column("error_code", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(["job_id"], ["analysis_jobs.job_id"]),
        sa.PrimaryKeyConstraint("job_id", "attempt_no"),
    )
    op.create_table(
        "teacher_decisions",
        sa.Column("decision_id", sa.String(), nullable=False),
        sa.Column("report_id", sa.String(), nullable=False),
        sa.Column("teacher_id", sa.String(), nullable=False),
        sa.Column("outcome", sa.String(length=32), nullable=False),
        sa.Column("rationale", sa.Text(), nullable=False),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["report_id"], ["analysis_reports.report_id"]),
        sa.PrimaryKeyConstraint("decision_id"),
    )
    op.create_index("ix_teacher_decisions_report_id", "teacher_decisions", ["report_id"])
    op.create_index("ix_teacher_decisions_teacher_id", "teacher_decisions", ["teacher_id"])
    op.create_index("ix_teacher_decisions_created_at", "teacher_decisions", ["created_at"])


def downgrade() -> None:
    op.drop_table("teacher_decisions")
    op.drop_table("analysis_attempts")
