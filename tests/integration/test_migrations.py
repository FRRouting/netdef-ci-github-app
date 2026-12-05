#  SPDX-License-Identifier: BSD-2-Clause
#
#  test_migrations.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

from __future__ import annotations

from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import Engine, text

from tests.conftest import IS_PG, TEST_DATABASE_URL

pytestmark = pytest.mark.skipif(not IS_PG, reason="migrations run only on PostgreSQL in the tests")

INDEX = "index_ci_jobs_on_job_ref"


def _alembic_config() -> Config:
    root = Path(__file__).resolve().parents[2]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.set_main_option("sqlalchemy.url", TEST_DATABASE_URL.replace("%", "%%"))
    return config


def _index_is_valid(engine: Engine) -> bool | None:
    with engine.connect() as conn:
        return conn.scalar(
            text("SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = :n"),
            {"n": INDEX},
        )


def test_interrupted_performance_indexes_migration_can_run_again(engine: Engine) -> None:
    """A cancelled CREATE INDEX CONCURRENTLY leaves the column added and an INVALID index, with 0003 not recorded."""
    from alembic import command

    config = _alembic_config()
    command.stamp(config, "0002_python_tables")
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE pg_index SET indisvalid = false WHERE indexrelid = CAST(:n AS regclass)"), {"n": INDEX}
        )
    assert _index_is_valid(engine) is False
    try:
        command.upgrade(config, "0003_performance_indexes")  # build_log already exists: no duplicate-column error
        assert _index_is_valid(engine) is True  # the leftover invalid index was built again
    finally:
        command.stamp(config, "head")
