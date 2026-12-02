#  SPDX-License-Identifier: BSD-2-Clause
#
#  github/build/pending_jobs.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""Final result of a CI job read from Bamboo when its status callback was lost (port of
Github::Build::Summary::PendingJobs; it lives next to `summary.py`, which cannot also be a package)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from netdef_ci import container
from netdef_ci.enums import RUNNING_STATUSES, Status
from netdef_ci.github.build import summary_refresh
from netdef_ci.github.topotest_failures.retrieve_error import schedule_fetch
from netdef_ci.helpers.logs import Log
from netdef_ci.jobs import queue as jobs_queue
from netdef_ci.models import AuditStatus, CiJob, Job

QUEUE = "sync_pending_jobs"
CONFIRM_ATTEMPTS = 5
CONFIRM_INTERVAL_SECONDS = 60  # multiplied by the attempt: 0, 1, 2, 3 and 4 minutes after the callback

Outcome = str  # "saved", "pending" (Bamboo has no final result yet) or "superseded"


def confirm_later(session: Session, job: CiJob, agent: str, attempt: int = 1) -> None:
    """A queued job reported its end (`/update/status`): it lost its in_progress callback. The callback alone cannot
    finish it, because a late callback of the attempt a ci:retry re-queued arrives the same way; the result is read
    from Bamboo instead. Bamboo sends that callback from a task inside the job, so its result is often not Finished
    at the first read: it is read again, at most CONFIRM_ATTEMPTS times. Does not commit."""
    key = f"confirm-{job.id}"
    if attempt == 1 and session.scalar(
        select(exists().where(Job.handler == QUEUE, Job.dedupe_key == key, Job.locked_at.is_(None)))
    ):
        return
    jobs_queue.enqueue(
        session,
        QUEUE,
        [job.id, agent, attempt],
        queue=QUEUE,
        delay_seconds=(attempt - 1) * CONFIRM_INTERVAL_SECONDS,
        dedupe_key=key,
        commit=False,
    )


def confirm_job(session: Session, job_id: int, agent: str, attempt: int) -> Outcome | None:
    """`sync_pending_jobs` job. A job already closed does not read Bamboo again, but its summary is still refreshed
    while its stage is open: a retry after the refresh failed to be scheduled must not leave the stage stuck."""
    job = session.get(CiJob, job_id)
    stage = job.stage if job is not None else None
    if job is None or stage is None:
        return None
    if job.state not in RUNNING_STATUSES:
        if stage.state in RUNNING_STATUSES:
            summary_refresh.schedule(session, job, commit=True)
        return None
    outcome = PendingJobs(container.github(job.check_suite), agent).confirm(session, job)
    if outcome == "pending" and attempt < CONFIRM_ATTEMPTS:
        confirm_later(session, job, agent, attempt + 1)
        session.commit()
    return outcome


def current_result(session: Session, job: CiJob, result: Any) -> bool:
    """Bamboo keeps only the latest result of a job key. Until it restarts a job that a ci:retry re-queued, that
    result is still the attempt that failed, so it only counts when it finished after the re-queue."""
    if not isinstance(result, dict) or result.get("lifeCycleState") != "Finished":
        return False
    if not job.retry:
        return True
    requeued = session.scalar(
        select(AuditStatus.created_at)
        .where(
            AuditStatus.auditable_type == "CiJob",
            AuditStatus.auditable_id == job.id,
            AuditStatus.status == Status.QUEUED,
        )
        .order_by(AuditStatus.created_at.desc())
        .limit(1)
    )
    if requeued is None:
        return True
    completed = _completed_time(result)
    return completed is not None and completed >= requeued


def _completed_time(result: dict[str, Any]) -> datetime | None:
    """`buildCompletedTime` as naive UTC, like the database timestamps."""
    try:
        value = datetime.fromisoformat(str(result.get("buildCompletedTime") or ""))
    except ValueError:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(UTC).replace(tzinfo=None)
    return value


class PendingJobs:
    def __init__(self, github: Any, agent: str) -> None:
        self.github = github
        self.agent = agent
        self.log = Log("pending_jobs")

    def confirm(self, session: Session, job: CiJob) -> Outcome:
        """The Bamboo read happens before the row lock and takes time: a callback may have closed the job, or a retry
        re-queued it, meanwhile; both already took care of it, so the result read is dropped. The status and its
        summary refresh are saved together, so a failed refresh leaves the job open for the next attempt."""
        attempt = job.retry or 0
        result = container.bamboo().result(job.job_ref or "", expand="")
        session.refresh(job, with_for_update=True)
        if job.state not in RUNNING_STATUSES or (job.retry or 0) != attempt:
            session.rollback()
            return "superseded"
        if not self.sync_job(session, job, result):
            session.rollback()
            return "pending"
        summary_refresh.schedule(session, job)
        session.commit()
        self.log.info("Job %s confirmed by Bamboo as %s", job.job_ref, job.state.label)
        return "saved"

    def sync_job(self, session: Session, job: CiJob, result: Any) -> bool:
        """Store the final result Bamboo gives for the job (not committed); returns whether the job changed. A failure
        gets the same follow-up as one reported by a callback: its topotest failures are fetched."""
        if not current_result(session, job, result):
            return False
        state = result.get("state")
        if state == "Successful":
            job.success(self.github, agent=self.agent, commit=False)
        elif state == "Failed":
            job.failure(self.github, agent=self.agent, commit=False)
            schedule_fetch(session, job)
        else:
            return False
        session.flush()
        job.update_execution_time(commit=False)
        return True
