#  SPDX-License-Identifier: BSD-2-Clause
#
#  github/update_status.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""Job status callback sent by Bamboo to `POST /update/status` (port of Github::UpdateStatus)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from netdef_ci import container
from netdef_ci.enums import Status
from netdef_ci.github.build import summary_refresh
from netdef_ci.github.build.pending_jobs import confirm_later
from netdef_ci.github.topotest_failures.retrieve_error import schedule_fetch
from netdef_ci.helpers.logs import Log
from netdef_ci.models import CiJob, TopotestFailure

Response = tuple[int, str]


class UpdateStatus:
    def __init__(self, session: Session, payload: dict[str, Any]) -> None:
        self.session = session
        # Bamboo's callback reports a failed job as "failed".
        self.status = "failure" if payload.get("status") == "failed" else payload.get("status")
        self.reference = payload.get("bamboo_ref") or "invalid_reference"
        self.job: CiJob | None = None
        if payload.get("bamboo_ref"):
            self.job = session.scalars(
                select(CiJob).where(CiJob.job_ref == payload["bamboo_ref"]).order_by(CiJob.id).limit(1)
            ).first()
        self.check_suite = self.job.check_suite if self.job else None
        self.failures = payload.get("failures") or []
        output = payload.get("output")
        self.summary = (output.get("summary") if isinstance(output, dict) else None) if "output" in payload else ""
        pr_id = (
            self.check_suite.pull_request.github_pr_id if self.check_suite and self.check_suite.pull_request else None
        )
        self.log = Log("github_update_status", pr_id)

    def update(self) -> Response:
        self.log.info("Updating status for job: %s with status: %s", self.reference, self.status)
        if self.job is None:
            self.log.error("CI JOB not found: '%s'", self.reference)
            return 404, "CI JOB not found"
        if self.job.state == Status.QUEUED and self.status != "in_progress" and self.job.name != "Checkout Code":
            return self._queued_job_update()
        if self.job.state == Status.IN_PROGRESS and self.status not in ("success", "failure"):
            return 304, "Not Modified"
        github = container.github(self.job.check_suite)
        return self._update_status(github)

    # ------------------------------------------------------------------
    def _update_status(self, github: Any) -> Response:
        job = self.job
        assert job is not None
        # One commit per callback (Bamboo sends hundreds per execution): the transition, its execution time, the
        # topotest failures and the debounced status job are stored together.
        try:
            if self.status == "in_progress":
                job.in_progress(github, commit=False)
            elif self.status == "success":
                job.success(github, commit=False)
                job.update_execution_time(commit=False)
            else:
                self._failure(github)
                job.update_execution_time(commit=False)
                job.summary = self.summary
            self._insert_new_job()
            self.session.commit()
            return 200, "Success"
        except Exception as error:
            self.session.rollback()
            self.log.error("%s %s", type(error).__name__, error)
            return 500, "Internal Server Error"

    def _queued_job_update(self) -> Response:
        """A queued job reporting its end lost its in_progress callback and would stay queued until the plan
        finishes. The callback alone cannot finish it (a late one of the attempt a ci:retry re-queued arrives the same
        way): `pending_jobs` reads the result from Bamboo and only takes one that finished after the re-queue."""
        job = self.job
        assert job is not None
        if job.stage_id is None or self.status not in ("success", "failure"):
            return 304, "Not Modified"
        self.log.warning("Job %s reported %s while queued: confirming with Bamboo", self.reference, self.status)
        confirm_later(self.session, job, "Github")
        self.session.commit()
        return 202, "Accepted"

    def _failure(self, github: Any) -> None:
        job = self.job
        assert job is not None
        job.failure(github, commit=False)
        if isinstance(self.failures, list) and self.failures:
            # A redelivered callback replaces the failures of the same attempt instead of adding them again.
            TopotestFailure.replace_for(self.session, job, self.failures)
            return
        schedule_fetch(self.session, job)

    def _insert_new_job(self) -> None:
        job = self.job
        assert job is not None
        # Debounce: only the last callback within STATUS_DEBOUNCE_SECONDS rebuilds the stage summary.
        summary_refresh.schedule(self.session, job)
