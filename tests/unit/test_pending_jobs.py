#  SPDX-License-Identifier: BSD-2-Clause
#
#  test_pending_jobs.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

from __future__ import annotations

from datetime import UTC, timedelta

from sqlalchemy import select

from netdef_ci.enums import Status
from netdef_ci.github.build import pending_jobs
from netdef_ci.github.build.pending_jobs import CONFIRM_ATTEMPTS, PendingJobs, confirm_job, current_result
from netdef_ci.github.build.retry import sync_reverted_check
from netdef_ci.github.retry.command import RetryCommand
from netdef_ci.helpers.db import utcnow
from netdef_ci.models import AuditRetry, AuditStatus, CiJob, Job, TopotestFailure
from netdef_ci.workers.revert_retry_check import revert_retry_check_job
from netdef_ci.workers.sync_pending_jobs import sync_pending_jobs_job
from tests import factories as f
from tests import payloads


def _finished(state: str, when=None) -> dict:
    return {"lifeCycleState": "Finished", "state": state, "buildCompletedTime": (when or utcnow()).isoformat()}


def _confirmations(session):
    return session.scalars(select(Job).where(Job.handler == pending_jobs.QUEUE).order_by(Job.id)).all()


# ---------------------------------------------------------------------------- current_result
def test_a_result_only_counts_when_it_finished_after_the_requeue(session, clients) -> None:
    w = f.World(session)
    job = w.tests_job
    assert not current_result(session, job, None)
    assert not current_result(session, job, {"lifeCycleState": "InProgress"})
    assert current_result(session, job, _finished("Failed"))  # first attempt: any final result
    job.retry = 1
    session.commit()
    assert current_result(session, job, _finished("Failed"))  # no re-queue audited
    session.add(AuditStatus(auditable_type="CiJob", auditable_id=job.id, status=Status.QUEUED, agent="Github"))
    session.commit()
    requeued = session.scalars(select(AuditStatus)).one().created_at
    assert not current_result(session, job, _finished("Failed", requeued - timedelta(minutes=1)))
    later = (requeued + timedelta(minutes=1)).replace(tzinfo=UTC)
    assert current_result(session, job, _finished("Successful", later))  # aware time converted to naive UTC
    assert not current_result(session, job, {"lifeCycleState": "Finished", "buildCompletedTime": "yesterday"})


# ---------------------------------------------------------------------------- confirmation chain
def test_confirmation_saves_the_bamboo_result(session, clients, bamboo, github) -> None:
    w = f.World(session)
    bamboo.job_results[w.tests_job.job_ref] = _finished("Successful")
    pending_jobs.confirm_later(session, w.tests_job, "Github")
    pending_jobs.confirm_later(session, w.tests_job, "Github")  # one waiting confirmation per job
    session.commit()
    assert len(_confirmations(session)) == 1
    sync_pending_jobs_job(w.tests_job.id, "Github", 1)
    session.expire_all()
    job = session.get(CiJob, w.tests_job.id)
    assert job.state == Status.SUCCESS
    assert session.scalars(select(Job).where(Job.handler == "ci_job_status")).all()  # the summary is refreshed


def test_confirmation_is_read_again_until_bamboo_finishes(session, clients, bamboo, github) -> None:
    w = f.World(session)
    bamboo.job_results[w.tests_job.job_ref] = {"lifeCycleState": "InProgress"}
    assert confirm_job(session, w.tests_job.id, "Github", 1) == "pending"
    [again] = _confirmations(session)
    assert again.args == [w.tests_job.id, "Github", 2]
    assert timedelta(seconds=50) < again.run_at - utcnow() <= timedelta(seconds=60)
    session.execute(Job.__table__.delete())
    session.commit()
    assert confirm_job(session, w.tests_job.id, "Github", CONFIRM_ATTEMPTS) == "pending"
    assert _confirmations(session) == []  # gives up: the watch dog remains the fallback


def test_failure_confirmed_by_bamboo_fetches_the_topotest_failures(session, clients, bamboo, github) -> None:
    w = f.World(session)
    bamboo.job_results[w.tests_job.job_ref] = _finished("Failed")
    assert confirm_job(session, w.tests_job.id, "Github", 1) == "saved"
    session.expire_all()
    assert session.get(CiJob, w.tests_job.id).state == Status.FAILURE
    assert session.scalars(select(Job).where(Job.handler == "fetch_topotest_failures")).one()


def test_unknown_or_closed_jobs_are_not_read_again(session, clients, bamboo, github) -> None:
    w = f.World(session, statuses=(Status.SUCCESS, Status.IN_PROGRESS))
    assert confirm_job(session, 999_999, "Github", 1) is None
    detached = f.job(session, w.suite, None)
    assert confirm_job(session, detached.id, "Github", 1) is None
    reads: list[str] = []
    bamboo.result = lambda ref, expand="": reads.append(ref)
    w.tests_job.status = Status.SUCCESS
    session.commit()
    assert confirm_job(session, w.tests_job.id, "Github", 1) is None  # closed, its stage still open
    assert reads == []
    assert session.scalars(select(Job).where(Job.handler == "ci_job_status")).all()


def test_a_job_closed_meanwhile_supersedes_the_bamboo_read(session, clients, bamboo, github) -> None:
    w = f.World(session)

    def closed_meanwhile(ref, expand=""):
        session.execute(CiJob.__table__.update().where(CiJob.id == w.tests_job.id).values(status=Status.SUCCESS))
        return _finished("Failed")

    bamboo.result = closed_meanwhile
    assert PendingJobs(github, "Github").confirm(session, w.tests_job) == "superseded"


def test_unknown_bamboo_state_changes_nothing(session, clients, github) -> None:
    w = f.World(session)
    assert not PendingJobs(github, "Github").sync_job(session, w.tests_job, _finished("Unknown"))


# ---------------------------------------------------------------------------- retry that Bamboo did not restart
def _failed_world(session, bamboo):
    w = f.World(session, statuses=(Status.SUCCESS, Status.FAILURE))
    bamboo.jobs["PROJ-PLAN-77"] = [
        {"name": "Tests job", "job_ref": "PROJ-PLAN-77-TST", "stage": "Tests"},
        {"name": "Build job", "job_ref": "PROJ-PLAN-77-BLD", "stage": "Build"},
    ]
    return w


def test_retry_refused_by_bamboo_is_reverted(session, clients, bamboo, github) -> None:
    w = _failed_world(session, bamboo)
    session.add(
        TopotestFailure(
            ci_job_id=w.tests_job.id, test_suite="s", test_case="c", message="m", execution_time=1, attempt=0
        )
    )
    session.commit()
    bamboo.restart_status = 500
    result = RetryCommand(session, payloads.check_run(int(w.tests_stage.check_ref))).start()
    assert result == (502, "Bamboo did not restart the build")
    session.expire_all()
    stage, job = session.get(type(w.tests_stage), w.tests_stage.id), session.get(CiJob, w.tests_job.id)
    assert stage.state == Status.FAILURE and job.state == Status.FAILURE
    assert job.retry == 0 and w.suite.retry == 0  # back to the attempt whose failures are stored
    assert session.scalars(select(AuditRetry)).all() == []  # no cooldown for the next ci:retry
    assert job.topotest_failures and job.topotest_failures[0].attempt == 0


def test_revert_without_github_is_finished_by_a_job(session, clients, bamboo, github) -> None:
    w = _failed_world(session, bamboo)
    bamboo.restart_status = 503
    original = type(w.tests_stage).failure

    def failing(self, *a, **k):
        raise RuntimeError("github down")

    type(w.tests_stage).failure = failing
    try:
        RetryCommand(session, payloads.check_run(int(w.tests_stage.check_ref))).start()
    finally:
        type(w.tests_stage).failure = original
    session.expire_all()
    assert session.get(type(w.tests_stage), w.tests_stage.id).state == Status.FAILURE
    revert = session.scalars(select(Job).where(Job.handler == "revert_retry_check")).all()
    assert [job.args[:2] for job in revert] == [["Stage", w.tests_stage.id]]
    revert_retry_check_job(*revert[0].args)
    assert github.calls_named("update_check_run") or github.calls_named("create")


def test_reverted_check_is_skipped_once_something_else_moved_it(session, clients, github) -> None:
    w = f.World(session, statuses=(Status.SUCCESS, Status.QUEUED))
    calls = len(github.calls)
    sync_reverted_check(session, "Stage", w.tests_stage.id, {"title": "t", "summary": "s"})
    sync_reverted_check(session, "Unknown", 1, {})
    sync_reverted_check(session, "CiJob", 999_999, {})
    assert len(github.calls) == calls
