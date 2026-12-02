#  SPDX-License-Identifier: BSD-2-Clause
#
#  workers/sync_pending_jobs.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""Confirms with Bamboo the result of a CI job whose status callback was lost (port of workers/sync_pending_jobs.rb;
the earlier-stage sync of that worker runs inside `Summary`, already in a job here)."""

from __future__ import annotations

from netdef_ci.github.build.pending_jobs import confirm_job
from netdef_ci.helpers.db import session_scope
from netdef_ci.jobs.registry import job_handler


@job_handler("sync_pending_jobs")
def sync_pending_jobs_job(ci_job_id: int, agent: str, attempt: int) -> None:
    with session_scope() as session:
        confirm_job(session, ci_job_id, agent, attempt)
