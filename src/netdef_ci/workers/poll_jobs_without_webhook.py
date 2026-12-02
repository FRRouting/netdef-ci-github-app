#  SPDX-License-Identifier: BSD-2-Clause
#
#  workers/poll_jobs_without_webhook.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""Detects the CI jobs that never call `/update/status` and reads their status from Bamboo
(port of workers/poll_jobs_without_webhook.rb; the logic is in `github/build/jobs_without_webhook.py`)."""

from __future__ import annotations

from netdef_ci.github.build import jobs_without_webhook
from netdef_ci.helpers.db import session_scope
from netdef_ci.jobs.registry import job_handler


@job_handler(jobs_without_webhook.DETECT)
def detect_jobs_without_webhook_job(check_suite_id: int) -> None:
    with session_scope() as session:
        jobs_without_webhook.detect(session, check_suite_id)


@job_handler(jobs_without_webhook.POLL)
def poll_jobs_without_webhook_job(check_suite_id: int) -> None:
    with session_scope() as session:
        jobs_without_webhook.poll(session, check_suite_id)
