#  SPDX-License-Identifier: BSD-2-Clause
#
#  github/re_run/failure_notice.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""Pull request comment explaining that a `ci:rerun` did not start anything (port of Github::ReRun::FailureNotice).
The thumbs-down reaction alone does not say why, nor that the user may simply ask again."""

from __future__ import annotations

from netdef_ci import container
from netdef_ci.helpers import metrics
from netdef_ci.helpers.logs import Log
from netdef_ci.models import PullRequest


def message(plan_name: str | None, reason: str) -> str:
    return (
        f"The `ci:rerun` request could not start the CI for plan `{plan_name}` ({reason}). "
        "Please comment `ci:rerun` again; if it keeps failing, contact the CI maintainers."
    )


def notify(pull_request: PullRequest, plan_name: str | None, reason: str, log: Log) -> None:
    """Best effort: an error is logged and counted, it never turns a failed rerun into a failing job."""
    try:
        github = container.github(pull_request.last_check_suite())
        metrics.track_github_notice(
            "rerun_failure_comment",
            lambda: github.add_comment(pull_request.github_pr_id, message(plan_name, reason), pull_request.repository),
        )
    except Exception as error:
        log.error(
            "rerun_failure_comment failed for PR %s: %s: %s", pull_request.github_pr_id, type(error).__name__, error
        )
