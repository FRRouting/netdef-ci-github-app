#  SPDX-License-Identifier: BSD-2-Clause
#
#  github/build/retry.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""Re-queues the stages and jobs of a check suite that did not pass, and puts them back when Bamboo does not restart
the build (port of Github::Build::Retry)."""

from __future__ import annotations

from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from netdef_ci import container
from netdef_ci.enums import Status
from netdef_ci.github.build.action import ordered_stage_configs, uninitialized_output
from netdef_ci.helpers.logs import Log
from netdef_ci.jobs import queue as jobs_queue
from netdef_ci.models import AuditRetry, CheckSuite, CiJob, Stage

REVERT_QUEUE = "revert_retry_check"
REVERT_DELAY_SECONDS = 60
REVERTABLE: dict[str, type[Stage] | type[CiJob]] = {"Stage": Stage, "CiJob": CiJob}


def sync_reverted_check(session: Session, record_class: str, record_id: int, output: dict[str, str]) -> None:
    """`revert_retry_check` job: the GitHub side of a revert that failed. Skipped once something else (a new retry)
    moved the record on from `failure`."""
    model = REVERTABLE.get(record_class)
    if model is None:
        return
    record = cast("Stage | CiJob | None", session.get(model, record_id))
    if record is None or record.state != Status.FAILURE or record.check_suite is None:
        return
    record.failure(container.github(record.check_suite), output=output)


class BuildRetry:
    """Re-queues the stages/jobs that did not pass (Github::Build::Retry)."""

    def __init__(self, session: Session, check_suite: CheckSuite, github: Any, audit_retry: AuditRetry) -> None:
        self.session = session
        self.check_suite = check_suite
        self.github = github
        self.audit_retry = audit_retry
        self.enqueued: list[Stage] = []
        assert check_suite.pull_request is not None
        self.log = Log("github_build_retry", check_suite.pull_request.github_pr_id)
        self.log.warning(">>>> Retrying check_suite: %s", check_suite.id)

    def enqueued_stages(self) -> None:
        for config in ordered_stage_configs(self.session):
            if not config.can_retry:
                continue
            # By configuration, not name: the name may carry the plan suffix (see Action._stage_name).
            stage = self.session.scalars(
                select(Stage)
                .where(Stage.check_suite_id == self.check_suite.id, Stage.stage_configuration_id == config.id)
                .order_by(Stage.id)
                .limit(1)
            ).first()
            if stage is None or stage.state == Status.SUCCESS:
                continue
            stage.enqueue(self.github, output=uninitialized_output(stage, self.check_suite.bamboo_ci_ref))
            self.enqueued.append(stage)

    def enqueued_failure_tests(self) -> None:
        for ci_job in [j for j in self.check_suite.ci_jobs if j.state != Status.SUCCESS]:
            if ci_job.stage is None or ci_job.stage.configuration is None or not ci_job.stage.configuration.can_retry:
                continue
            self.log.warning("Enqueue CiJob: %s", ci_job.id)
            ci_job.enqueue(self.github, commit=False)
            ci_job.retry = (ci_job.retry or 0) + 1
            self.audit_retry.ci_jobs.append(ci_job)
        self.session.commit()

    def revert(self, reason: str) -> None:
        """Bamboo did not restart the build: put what this retry enqueued back to failure (and each job back to the
        attempt that failed, whose failure details are read by attempt), so the stages can be retried again instead of
        staying queued until the timeout. Best effort per record: a GitHub error only defers its check run update."""
        output = {"title": "Retry failed", "summary": reason}
        records: list[Stage | CiJob] = [*self.enqueued, *self.audit_retry.ci_jobs]
        for record in records:
            try:
                if isinstance(record, CiJob):
                    record.retry = max((record.retry or 0) - 1, 0)
                record.failure(self.github, output=output)
            except Exception as error:
                self.session.rollback()
                self.log.error(
                    "Could not revert %s %s: %s: %s", type(record).__name__, record.id, type(error).__name__, error
                )
                self._save_failure(record, output)

    def _save_failure(self, record: Stage | CiJob, output: dict[str, str]) -> None:
        """The retry is refused while a stage is queued, so the failure is stored without waiting for GitHub; the check
        run is updated by a `revert_retry_check` job."""
        if isinstance(record, CiJob):
            record.retry = max((record.retry or 0) - 1, 0)
        record.status = Status.FAILURE
        jobs_queue.enqueue(
            self.session,
            "revert_retry_check",
            [type(record).__name__, record.id, output],
            queue=REVERT_QUEUE,
            delay_seconds=REVERT_DELAY_SECONDS,
        )
