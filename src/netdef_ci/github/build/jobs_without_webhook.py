#  SPDX-License-Identifier: BSD-2-Clause
#
#  github/build/jobs_without_webhook.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""CI jobs whose Bamboo task list lacks the GitHub Check scripts never call `/update/status`: they are detected from
the plan's Bamboo Specs and their status is read from Bamboo by a chain of jobs, one chain per execution, until none of
them is open (port of Github::Build::JobsWithoutWebhook)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from netdef_ci import container
from netdef_ci.enums import RUNNING_STATUSES, Status
from netdef_ci.github.build import summary_refresh
from netdef_ci.github.build.pending_jobs import PendingJobs
from netdef_ci.github.build.webhook_detector import WebhookDetector
from netdef_ci.helpers import metrics
from netdef_ci.helpers.config import get_settings
from netdef_ci.helpers.logs import Log
from netdef_ci.jobs import queue as jobs_queue
from netdef_ci.models import CheckSuite, CiJob, Job

QUEUE = "poll_jobs_without_webhook"
DETECT = "detect_jobs_without_webhook"
POLL = "poll_jobs_without_webhook"
AGENT = "BambooPolling"


def _key(check_suite: CheckSuite) -> str:
    return f"suite-{check_suite.id}"


def _waiting(session: Session, handler: str, check_suite: CheckSuite) -> bool:
    """A job of `handler` for the suite that has not started: the running one (locked) must not stop its own next
    run from being scheduled."""
    return bool(
        session.scalar(
            select(
                exists().where(
                    Job.handler == handler,
                    Job.dedupe_key == _key(check_suite),
                    Job.locked_at.is_(None),
                    Job.failed_at.is_(None),
                )
            )
        )
    )


def detect_later(session: Session, check_suite: CheckSuite) -> None:
    """Reading the plan's Bamboo Specs can take seconds, so the detection runs in its own job, which then starts the
    polling. Commits the job."""
    if _waiting(session, DETECT, check_suite):
        return
    jobs_queue.enqueue(session, DETECT, [check_suite.id], queue=QUEUE, dedupe_key=_key(check_suite))


def detect(session: Session, check_suite_id: int) -> None:
    """`detect_jobs_without_webhook` job. Jobs are created with `webhook = true`, so until this runs (or when Bamboo
    does not give the specs) they keep the callback behaviour. Finished jobs are checked too: the watch dog may close
    one before this runs, and a partial retry re-opens it with the flag it has."""
    check_suite = session.get(CheckSuite, check_suite_id)
    if check_suite is None:
        return
    detector = WebhookDetector(check_suite)
    for job in session.scalars(
        select(CiJob).where(CiJob.check_suite_id == check_suite.id, CiJob.webhook.is_(True)).order_by(CiJob.id)
    ):
        if not detector.webhook(job.name, job.job_ref):
            job.webhook = False
    session.commit()
    schedule(session, check_suite)


def schedule(session: Session, check_suite: CheckSuite) -> None:
    """Next poll of the chain, JOBS_WITHOUT_WEBHOOK_POLL_SECONDS from now, unless one is already waiting."""
    if not pollable(session, check_suite) or _waiting(session, POLL, check_suite):
        return
    jobs_queue.enqueue(
        session,
        POLL,
        [check_suite.id],
        queue=QUEUE,
        delay_seconds=get_settings().jobs_without_webhook_poll_seconds,
        dedupe_key=_key(check_suite),
    )


def pollable(session: Session, check_suite: CheckSuite) -> bool:
    """The chain stops once every job without webhook is final, the execution is closed or a newer one replaced it."""
    return bool(_open_jobs(session, check_suite)) and check_suite.is_running() and not _superseded(session, check_suite)


def poll(session: Session, check_suite_id: int) -> None:
    """`poll_jobs_without_webhook` job. Nothing else schedules the chain again, so an error must not end it (nor
    reach the queue, whose retry would run next to the new poll: two chains for one execution); the next poll reads
    the jobs again."""
    check_suite = session.get(CheckSuite, check_suite_id)
    if check_suite is None or not pollable(session, check_suite):
        return
    try:
        JobsWithoutWebhook(session, check_suite).poll()
    except Exception as error:
        session.rollback()
        Log("github_build_action").error(
            "Polling Check Suite %s failed: %s: %s", check_suite_id, type(error).__name__, error
        )
    schedule(session, check_suite)


def _open_jobs(session: Session, check_suite: CheckSuite) -> list[CiJob]:
    return list(
        session.scalars(
            select(CiJob)
            .where(
                CiJob.check_suite_id == check_suite.id,
                CiJob.webhook.is_(False),
                CiJob.status.in_(list(RUNNING_STATUSES)),
            )
            .order_by(CiJob.id)
        )
    )


def _superseded(session: Session, check_suite: CheckSuite) -> bool:
    """A newer execution of the same pull request and plan was started in Bamboo."""
    return bool(
        session.scalar(
            select(
                exists().where(
                    CheckSuite.pull_request_id == check_suite.pull_request_id,
                    CheckSuite.plan_id == check_suite.plan_id
                    if check_suite.plan_id is not None
                    else CheckSuite.plan_id.is_(None),
                    CheckSuite.bamboo_ci_ref.is_not(None),
                    CheckSuite.id > check_suite.id,
                )
            )
        )
    )


class JobsWithoutWebhook:
    def __init__(self, session: Session, check_suite: CheckSuite) -> None:
        assert check_suite.pull_request is not None
        self.session = session
        self.check_suite = check_suite
        self.github = container.github(check_suite)
        self.pending_jobs = PendingJobs(self.github, AGENT)
        self.log = Log("github_build_action", check_suite.pull_request.github_pr_id)

    def poll(self) -> None:
        for job in _open_jobs(self.session, self.check_suite):
            self._poll_job(job)

    def _poll_job(self, job: CiJob) -> None:
        """An error on one job must not stop the others: the next poll reads it again."""
        try:
            attempt = job.retry or 0
            result = metrics.track_bamboo(
                "poll_job_without_webhook", lambda: container.bamboo().result(job.job_ref or "", expand="")
            )
            if isinstance(result, dict):
                self._apply(job, attempt, result)
        except Exception as error:
            self.session.rollback()
            self.log.error("Polling %s failed: %s: %s", job.job_ref, type(error).__name__, error)

    def _apply(self, job: CiJob, attempt: int, result: dict[str, Any]) -> None:
        """The Bamboo read takes time: a callback may have closed the job, or a retry re-queued it, meanwhile. The
        status and its summary refresh are saved together, so a failed refresh leaves the job open for the next poll."""
        self.session.refresh(job, with_for_update=True)
        if job.state not in RUNNING_STATUSES or (job.retry or 0) != attempt:
            self.session.rollback()
            return
        if result.get("lifeCycleState") == "InProgress":
            changed = job.state == Status.QUEUED
            if changed:
                job.in_progress(self.github, agent=AGENT, commit=False)
        else:
            changed = self.pending_jobs.sync_job(self.session, job, result)
        if not changed:
            self.session.rollback()
            return
        summary_refresh.schedule(self.session, job)
        self.session.commit()
        self.log.info("Job without webhook %s is now %s", job.job_ref, job.state.label)
