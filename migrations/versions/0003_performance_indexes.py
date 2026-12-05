#  SPDX-License-Identifier: BSD-2-Clause
#
#  versions/0003_performance_indexes.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""Indexes for the lookups done on every Bamboo callback, webhook and metrics scrape, and the `ci_jobs.build_log`
column that caches the tail of a failed build log.

On PostgreSQL the indexes are built with CREATE INDEX CONCURRENTLY, so the migration does not block writes on the
large `ci_jobs` / `check_suites` tables while it runs.

The index builds commit outside the migration's transaction, so a failed or cancelled run leaves part of the work done
while the revision is not recorded. Every step is therefore safe to repeat: the column is only added when it is
missing, and an index left INVALID by an interrupted concurrent build is dropped and built again.

Revision ID: 0003_performance_indexes
Revises: 0002_python_tables
"""

import sqlalchemy as sa
from alembic import op

revision = "0003_performance_indexes"
down_revision = "0002_python_tables"
branch_labels = None
depends_on = None

# (index name, table, columns, PostgreSQL operator classes)
INDEXES: list[tuple[str, str, list[str], dict[str, str]]] = [
    ("index_ci_jobs_on_job_ref", "ci_jobs", ["job_ref"], {}),
    ("index_ci_jobs_on_updated_at", "ci_jobs", ["updated_at"], {}),
    ("index_check_suites_on_bamboo_ci_ref", "check_suites", ["bamboo_ci_ref"], {}),
    # text_pattern_ops serves both `=` and the prefix match of `ci:rerun #<short sha>`.
    (
        "index_check_suites_on_commit_sha_ref",
        "check_suites",
        ["commit_sha_ref"],
        {"commit_sha_ref": "text_pattern_ops"},
    ),
    ("index_stages_on_check_ref", "stages", ["check_ref"], {}),
    ("index_stages_on_updated_at", "stages", ["updated_at"], {}),
    ("index_pull_requests_on_github_pr_id_and_repository", "pull_requests", ["github_pr_id", "repository"], {}),
    ("index_plans_on_github_repo_name", "plans", ["github_repo_name"], {}),
    ("index_github_users_on_github_login", "github_users", ["github_login"], {}),
    ("index_pull_request_subscriptions_on_target", "pull_request_subscriptions", ["target"], {}),
]


def _invalid_indexes(bind: sa.engine.Connection) -> set[str]:
    """Indexes an interrupted CREATE INDEX CONCURRENTLY left behind: they exist, so IF NOT EXISTS would keep them, but
    PostgreSQL never uses them."""
    rows = bind.execute(
        sa.text(
            "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE NOT i.indisvalid AND c.relname = ANY(:names)"
        ),
        {"names": [name for name, _table, _columns, _ops in INDEXES]},
    )
    return {row[0] for row in rows}


def upgrade() -> None:
    bind = op.get_bind()
    if "build_log" not in {column["name"] for column in sa.inspect(bind).get_columns("ci_jobs")}:
        op.add_column("ci_jobs", sa.Column("build_log", sa.Text()))
    postgresql = bind.dialect.name == "postgresql"
    if not postgresql:
        for name, table, columns, _ops in INDEXES:
            op.create_index(name, table, columns, if_not_exists=True)
        return
    # CREATE INDEX CONCURRENTLY cannot run inside a transaction.
    with op.get_context().autocommit_block():
        for name in sorted(_invalid_indexes(bind)):
            op.drop_index(name, postgresql_concurrently=True, if_exists=True)
        for name, table, columns, ops in INDEXES:
            op.create_index(name, table, columns, postgresql_concurrently=True, postgresql_ops=ops, if_not_exists=True)


def downgrade() -> None:
    for name, table, _columns, _ops in reversed(INDEXES):
        op.drop_index(name, table_name=table, if_exists=True)
    op.drop_column("ci_jobs", "build_log")
