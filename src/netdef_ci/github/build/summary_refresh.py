#  SPDX-License-Identifier: BSD-2-Clause
#
#  github/build/summary_refresh.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""Schedules the `ci_job_status` job that rebuilds the stage summaries after a CI job changed status
(port of Github::Build::SummaryRefresh)."""

from __future__ import annotations

from sqlalchemy.orm import Session

from netdef_ci.helpers.config import get_settings
from netdef_ci.helpers.logs import Log
from netdef_ci.jobs import queue as jobs_queue
from netdef_ci.models import CiJob


def schedule(session: Session, job: CiJob, *, commit: bool = False) -> bool:
    """Debounced: one pending `ci_job_status` per execution, on the pull request's numeric queue (updates of a pull
    request are processed in order by one worker), STATUS_DEBOUNCE_SECONDS later. Only the current execution of the
    pull request is refreshed: a stopped one must not reopen its check runs. Returns whether it was scheduled."""
    check_suite = job.check_suite
    assert check_suite is not None and check_suite.pull_request is not None
    pull_request = check_suite.pull_request
    if not pull_request.current_execution(check_suite):
        return False
    queue = int(pull_request.github_pr_id) % 10
    ref = check_suite.bamboo_ci_ref or ""
    Log("summary_refresh", pull_request.github_pr_id).info(
        "Scheduling the summary refresh of %s for job %s (queue %s)", ref, job.id, queue
    )
    jobs_queue.replace_pending(
        session,
        "ci_job_status",
        ref,
        [ref, job.id],
        queue=queue,
        delay_seconds=get_settings().status_debounce_seconds,
        commit=commit,
    )
    return True
