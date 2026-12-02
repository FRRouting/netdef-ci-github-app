#  SPDX-License-Identifier: BSD-2-Clause
#
#  workers/revert_retry_check.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""GitHub update of a check that a failed `ci:retry` put back to failure (port of workers/revert_retry_check.rb)."""

from __future__ import annotations

from netdef_ci.github.build.retry import sync_reverted_check
from netdef_ci.helpers.db import session_scope
from netdef_ci.jobs.registry import job_handler


@job_handler("revert_retry_check")
def revert_retry_check_job(record_class: str, record_id: int, output: dict[str, str]) -> None:
    with session_scope() as session:
        sync_reverted_check(session, record_class, record_id, output)
