#  SPDX-License-Identifier: BSD-2-Clause
#
#  versions/0004_attempts_and_webhook.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""Columns of the Ruby 2.5.0 / PR 155 changes: the attempt of each topotest failure and whether a CI job calls back.

- `topotest_failures.attempt`: partial retries reuse the CiJob, so each failure records the attempt (`ci_jobs.retry`)
  it came from. Existing failures get the number of partial retries of their job made before they were recorded.
  The index on `ci_job_id` is replaced by one on `(ci_job_id, attempt)`.
- `ci_jobs.webhook`: false for a job whose Bamboo task list lacks the GitHub Check scripts, so it never calls
  `/update/status` and its status is polled from Bamboo instead. Existing jobs keep the callback behaviour.

The Ruby application adds the same columns (migrations 20261118120000 and 20261121120000); a database it already
migrated is left as it is.

Revision ID: 0004_attempts_and_webhook
Revises: 0003_performance_indexes
"""

import sqlalchemy as sa
from alembic import op

revision = "0004_attempts_and_webhook"
down_revision = "0003_performance_indexes"
branch_labels = None
depends_on = None

BACKFILL_ATTEMPTS = """
UPDATE topotest_failures
SET attempt = (
    SELECT COUNT(*)
    FROM audit_retries_ci_jobs
    JOIN audit_retries ON audit_retries.id = audit_retries_ci_jobs.audit_retry_id
    WHERE audit_retries_ci_jobs.ci_job_id = topotest_failures.ci_job_id
      AND audit_retries.created_at <= topotest_failures.created_at
)
"""


def _columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "attempt" not in _columns("topotest_failures"):
        op.add_column(
            "topotest_failures", sa.Column("attempt", sa.Integer(), nullable=False, server_default=sa.text("0"))
        )
        op.execute(BACKFILL_ATTEMPTS)
    op.create_index(
        "index_topotest_failures_on_ci_job_id_and_attempt",
        "topotest_failures",
        ["ci_job_id", "attempt"],
        if_not_exists=True,
    )
    op.drop_index("index_topotest_failures_on_ci_job_id", table_name="topotest_failures", if_exists=True)
    if "webhook" not in _columns("ci_jobs"):
        op.add_column("ci_jobs", sa.Column("webhook", sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade() -> None:
    op.drop_column("ci_jobs", "webhook")
    op.create_index("index_topotest_failures_on_ci_job_id", "topotest_failures", ["ci_job_id"], if_not_exists=True)
    op.drop_index("index_topotest_failures_on_ci_job_id_and_attempt", table_name="topotest_failures", if_exists=True)
    op.drop_column("topotest_failures", "attempt")
