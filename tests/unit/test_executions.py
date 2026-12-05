#  SPDX-License-Identifier: BSD-2-Clause
#
#  test_executions.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from netdef_ci.clients.github import GithubError, GithubNotFound
from netdef_ci.enums import Status
from netdef_ci.helpers.db import utcnow
from netdef_ci.models import AuditRetry, CheckSuite, CiJob, GithubUser, Job, Stage
from netdef_ci.workers.create_execution_by_command import CreateExecutionByCommand
from netdef_ci.workers.create_execution_by_comment import CreateExecutionByComment
from netdef_ci.workers.create_execution_by_plan import CreateExecutionByPlan
from tests import factories as f
from tests import payloads

JOBS = [
    {"name": "Build job", "job_ref": "PROJ-PLAN-1-BLD", "stage": "Build"},
    {"name": "Tests job", "job_ref": "PROJ-PLAN-1-TST", "stage": "Tests"},
    {"name": "Unmapped", "job_ref": "PROJ-PLAN-1-X", "stage": "Unknown stage"},
]


@pytest.fixture
def ready(session, clients, bamboo):
    """Repository with one plan, two configured stages and a PR without executions yet."""
    f.default_stage_configs(session)
    pr = f.pull_request(session, number=7)
    plan = f.plan(session, pull_request=pr)
    bamboo.default_jobs = JOBS
    return pr, plan


def test_new_execution_starts_plan_and_creates_stages_and_jobs(session, ready, bamboo, github, slack) -> None:
    pr, plan = ready
    status = CreateExecutionByPlan.run(session, pr.id, payloads.pull_request(), plan.id)
    assert status == (200, "Pull Request created")
    suite = session.scalars(select(CheckSuite)).one()
    assert (suite.author, suite.commit_sha_ref, suite.base_sha_ref, suite.merge_branch, suite.work_branch) == (
        "alice",
        payloads.SHA,
        payloads.BASE_SHA,
        "main",
        "feature",
    )
    assert suite.plan_id == plan.id and suite.bamboo_ci_ref == "PROJ-PLAN-1"
    assert bamboo.submissions[0]["variables"] == [{"name": "signature_secret", "value": "test-secret"}]
    assert bamboo.comments and bamboo.comments[0][0] == "PROJ-PLAN-1"
    stages = session.scalars(select(Stage).order_by(Stage.id)).all()
    assert [(s.name, s.state) for s in stages] == [("Build", Status.QUEUED), ("Tests", Status.QUEUED)]
    assert [r["name"] for r in github.check_runs.values()] == ["[CI] Build", "[CI] Tests"]
    jobs = session.scalars(select(CiJob).order_by(CiJob.id)).all()
    assert [(j.name, j.stage.name, j.state) for j in jobs] == [
        ("Build job", "Build", Status.QUEUED),
        ("Tests job", "Tests", Status.QUEUED),
    ]
    timeout = session.scalars(select(Job).where(Job.handler == "timeout_execution")).one()
    assert timeout.args == [suite.id] and timedelta(minutes=9) < timeout.run_at - utcnow() <= timedelta(minutes=10)
    assert slack.names() == ["started"]
    user = session.scalars(select(GithubUser)).one()
    assert user.github_id == 4242 and user.github_login == "user4242"
    assert suite.github_user_id == user.id and pr.github_user_id == user.id  # linked by the job, not the webhook


def test_user_lookup_failure_does_not_stop_the_execution(session, ready, bamboo, github, monkeypatch) -> None:
    pr, plan = ready

    def explode(_github_id):
        raise RuntimeError("GitHub users down")

    monkeypatch.setattr(github, "fetch_username", explode)
    assert CreateExecutionByPlan.run(session, pr.id, payloads.pull_request(), plan.id) == (200, "Pull Request created")
    assert bamboo.submissions  # the plan was started
    user = session.scalars(select(GithubUser)).one()
    assert user.github_id == 4242 and user.github_login is None  # row kept, details unknown


def test_previous_running_execution_is_cancelled_and_linked(session, ready, bamboo, github) -> None:
    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    old = w.suite
    code = CreateExecutionByPlan.run(
        session, w.pr.id, payloads.pull_request(sha="9" * 40, number=w.pr.github_pr_id), w.plan.id
    )
    assert code == (200, "Pull Request created")
    for obj in (old, w.build_job, w.tests_job, w.build_stage, w.tests_stage):
        session.refresh(obj)
    assert (w.build_job.state, w.tests_job.state) == (Status.CANCELLED, Status.CANCELLED)
    assert (w.build_stage.state, w.tests_stage.state) == (Status.CANCELLED, Status.CANCELLED)
    assert old.stopped_in_stage_id == w.build_stage.id
    new = session.scalars(select(CheckSuite).order_by(CheckSuite.id.desc())).first()
    assert new.id != old.id and new.cancelled_previous_check_suite_id == old.id
    assert bamboo.stopped == ["PROJ-PLAN-77"]
    assert bamboo.cancel_comments == [("PROJ-PLAN-77", "PROJ-PLAN-1")]
    assert len(github.calls_named("cancelled")) == 2  # one check run per stage; jobs own no GitHub check run


def test_finished_previous_execution_is_not_stopped(session, ready, bamboo) -> None:
    w = f.World(session, statuses=(Status.SUCCESS, Status.SUCCESS))
    CreateExecutionByPlan.run(session, w.pr.id, payloads.pull_request(number=w.pr.github_pr_id), w.plan.id)
    assert bamboo.stopped == [] and bamboo.cancel_comments == []


@pytest.mark.parametrize(
    ("status", "text", "expected"), [(429, "reached the maximum number of concurrent builds", 429), (500, "boom", 500)]
)
def test_bamboo_rejection_creates_no_stages(session, ready, bamboo, status, text, expected) -> None:
    pr, plan = ready
    bamboo.submit_status, bamboo.submit_text = status, text
    assert CreateExecutionByPlan.run(session, pr.id, payloads.pull_request(), plan.id) == (
        expected,
        "Failed to create CI Plan",
    )
    assert session.scalars(select(Stage)).all() == [] and session.scalars(select(Job)).all() == []


def test_unreachable_bamboo_is_418(session, ready, bamboo) -> None:
    pr, plan = ready
    bamboo.unreachable = True
    assert CreateExecutionByPlan.run(session, pr.id, payloads.pull_request(), plan.id)[0] == 418


def test_empty_running_plan_defers_the_github_setup(session, ready, bamboo) -> None:
    pr, plan = ready
    bamboo.default_jobs = []
    assert CreateExecutionByPlan.run(session, pr.id, payloads.pull_request(), plan.id) == (
        202,
        "GitHub checks setup scheduled",
    )
    job = session.scalars(select(Job).where(Job.handler == "setup_github_checks")).one()
    assert job.args[0] == session.scalars(select(CheckSuite)).one().id


def test_missing_plan_and_invalid_payload(session, ready) -> None:
    pr, plan = ready
    assert CreateExecutionByPlan.run(session, pr.id, payloads.pull_request(), 9999) == (422, "Plan not found")
    bad = payloads.pull_request()
    del bad["pull_request"]["head"]["sha"]
    assert CreateExecutionByPlan.run(session, pr.id, bad, plan.id) == (422, "Failed to save Check Suite")


def test_multi_plan_names_stages_per_plan(session, ready, monkeypatch, settings) -> None:
    pr, plan = ready
    other = f.plan(session, name="plan-b", bamboo="PROJ-B", pull_request=pr)
    monkeypatch.setattr(settings, "multi_plan", True)
    CreateExecutionByPlan.run(session, pr.id, payloads.pull_request(), plan.id)
    names = [s.name for s in session.scalars(select(Stage).order_by(Stage.id))]
    assert names == ["Build - plan-a", "Tests - plan-a"]
    assert other


def test_multi_plan_counts_the_plans_of_the_repository(session, ready, monkeypatch, settings) -> None:
    pr, plan = ready
    f.plan(session, name="plan-b", bamboo="PROJ-B")  # moved to another pull request of the same repository
    monkeypatch.setattr(settings, "multi_plan", True)
    CreateExecutionByPlan.run(session, pr.id, payloads.pull_request(), plan.id)
    names = [s.name for s in session.scalars(select(Stage).order_by(Stage.id))]
    assert names == ["Build - plan-a", "Tests - plan-a"]


def test_suffixed_checks_of_every_plan_are_not_skipped(session, ready, github, settings) -> None:
    from netdef_ci.github.build.skip_old_tests import SkipOldTests

    pr, plan = ready
    f.plan(session, name="plan-b", bamboo="PROJ-B")
    app = {"name": settings.github_app_name}
    runs = [
        {"id": 1, "name": "[CI] Tests - plan-b", "app": app},
        {"id": 2, "name": "[CI] Build", "app": app},
        {"id": 3, "name": "[CI] Removed - plan-a", "app": app},
    ]
    github.check_runs_for_ref = lambda *_a, **_k: {"check_runs": runs}
    SkipOldTests(f.check_suite(session, pr, plan)).skip_old_tests()
    assert [args[0] for args in github.calls_named("skipped")] == [3]


def test_start_in_progress_stage_is_announced_immediately(session, clients, bamboo, github) -> None:
    configs = f.default_stage_configs(session)
    configs[0].start_in_progress = True
    session.commit()
    pr = f.pull_request(session, number=7)
    plan = f.plan(session, pull_request=pr)
    bamboo.default_jobs = JOBS
    CreateExecutionByPlan.run(session, pr.id, payloads.pull_request(), plan.id)
    build_stage = session.scalars(select(Stage).where(Stage.name == "Build")).one()
    job = session.scalars(select(CiJob).where(CiJob.name == "Build job")).one()
    assert build_stage.state == Status.IN_PROGRESS and job.state == Status.IN_PROGRESS


def test_old_checks_of_this_app_are_skipped_but_foreign_ones_are_not(session, ready, github) -> None:
    pr, plan = ready
    github.listed_check_runs["queued"] = [
        {"id": 1, "name": "[CI] Removed stage", "app": {"name": "NetDEF CI Hook"}},
        {"id": 2, "name": "[CI] Build", "app": {"name": "NetDEF CI Hook"}},
        {"id": 3, "name": "lint", "app": {"name": "Other App"}},
    ]
    CreateExecutionByPlan.run(session, pr.id, payloads.pull_request(), plan.id)
    skipped = github.calls_named("skipped")
    assert [c[0] for c in skipped] == [1]
    assert [c[2] for c in github.calls_named("check_runs_for_ref")] == [None]  # one listing, every status
    assert skipped[0][1] == {"title": "[CI] Removed stage summary", "summary": "Old test suite, skipping..."}


# ---------------------------------------------------------------------------- failures part-way (Ruby incident 2026-11-09)
def setup_jobs(session) -> list[Job]:
    return list(session.scalars(select(Job).where(Job.handler == "setup_github_checks").order_by(Job.id)))


@pytest.mark.parametrize("with_previous", [False, True])
def test_github_authentication_failure_leaves_no_check_suite_and_does_not_call_bamboo(
    session, ready, bamboo, github, with_previous
) -> None:
    pr, plan = ready
    if with_previous:
        w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
        pr, plan = w.pr, w.plan
    suites_before = session.scalars(select(CheckSuite)).all()
    github.fail_auth = True
    status = CreateExecutionByPlan.run(session, pr.id, payloads.pull_request(number=pr.github_pr_id), plan.id)
    assert status[0] == 503
    assert session.scalars(select(CheckSuite)).all() == suites_before
    assert bamboo.submissions == [] and bamboo.stopped == []
    retry = session.scalars(select(Job).where(Job.handler == "create_execution_by_plan")).one()
    assert retry.args[:4] == [pr.id, payloads.pull_request(number=pr.github_pr_id), plan.id, 2]
    assert retry.max_attempts == 1 and retry.queue == "create_execution_by_plan"


def test_authentication_retry_is_dropped_when_a_newer_execution_exists(session, ready, bamboo) -> None:
    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    newer = f.check_suite(session, w.pr, w.plan, ref="PROJ-PLAN-78")
    status = CreateExecutionByPlan.run(
        session, w.pr.id, payloads.pull_request(number=w.pr.github_pr_id), w.plan.id, 2, w.suite.id
    )
    assert status == (409, "Superseded by a newer execution")
    assert bamboo.submissions == [] and bamboo.stopped == []
    assert session.scalars(select(CheckSuite).order_by(CheckSuite.id.desc())).first().id == newer.id


def test_authentication_retries_are_bounded(session, ready, bamboo, github, settings) -> None:
    pr, plan = ready
    github.fail_auth = True
    status = CreateExecutionByPlan.run(session, pr.id, payloads.pull_request(), plan.id, settings.job_max_attempts)
    assert status[0] == 503
    assert session.scalars(select(Job)).all() == [] and bamboo.submissions == []


@pytest.mark.parametrize(
    "error", [GithubNotFound(404, "Not Found"), httpx.ConnectError("getaddrinfo failed")], ids=["404", "dns"]
)
def test_github_error_after_start_plan_defers_the_checks_setup(session, ready, bamboo, github, settings, error) -> None:
    pr, plan = ready
    github.failures["create"] = [error]
    status = CreateExecutionByPlan.run(session, pr.id, payloads.pull_request(), plan.id)
    assert status == (202, "GitHub checks setup scheduled")
    assert len(bamboo.submissions) == 1
    suite = session.scalars(select(CheckSuite)).one()
    assert suite.bamboo_ci_ref == "PROJ-PLAN-1" and suite.plan_id == plan.id
    job = setup_jobs(session)[0]
    assert job.args == [suite.id, plan.id, [], False]
    assert job.queue == "create_execution_by_plan" and job.max_attempts == settings.job_max_attempts
    # Short delay: Bamboo callbacks are dropped until the resume creates the CI jobs.
    assert timedelta(seconds=5) < job.run_at - utcnow() <= timedelta(seconds=10)


def test_previous_execution_started_without_stages_is_stopped(session, ready, bamboo, github) -> None:
    """PR 8118: the previous job started FRR-PULLREQ3-24204 and died before creating any stage."""
    pr, plan = ready
    started = f.check_suite(session, pr, plan, ref="FRR-PULLREQ3-24204")
    CreateExecutionByPlan.run(session, pr.id, payloads.pull_request(sha="9" * 40), plan.id)
    assert bamboo.stopped == ["FRR-PULLREQ3-24204"]
    assert bamboo.events.index(("stop", "FRR-PULLREQ3-24204")) < bamboo.events.index(("submit", "9" * 40))
    new = session.scalars(select(CheckSuite).order_by(CheckSuite.id.desc())).first()
    assert new.cancelled_previous_check_suite_id == started.id
    assert bamboo.cancel_comments == [("FRR-PULLREQ3-24204", "PROJ-PLAN-1")]


def test_previous_execution_without_stages_already_finished_in_bamboo_is_not_stopped(session, ready, bamboo) -> None:
    pr, plan = ready
    f.check_suite(session, pr, plan, ref="PROJ-PLAN-5")
    bamboo.is_stopped = lambda _ref: True  # Bamboo reports it finished
    CreateExecutionByPlan.run(session, pr.id, payloads.pull_request(sha="9" * 40), plan.id)
    assert bamboo.stopped == [] and bamboo.cancel_comments == []


def test_newer_suite_without_bamboo_reference_is_ignored(session, ready, bamboo, github) -> None:
    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    orphan = CheckSuite(
        pull_request_id=w.pr.id, author="alice", commit_sha_ref="8" * 40, base_sha_ref="b" * 40, plan_id=None
    )
    session.add(orphan)
    session.commit()
    CreateExecutionByPlan.run(
        session, w.pr.id, payloads.pull_request(sha="9" * 40, number=w.pr.github_pr_id), w.plan.id
    )
    assert bamboo.stopped == ["PROJ-PLAN-77"]
    for stage in (w.build_stage, w.tests_stage):
        session.refresh(stage)
        assert stage.state == Status.CANCELLED
    new = session.scalars(select(CheckSuite).order_by(CheckSuite.id.desc())).first()
    assert new.cancelled_previous_check_suite_id == w.suite.id


def test_bamboo_is_stopped_before_github_and_a_github_error_does_not_block_the_new_build(
    session, ready, bamboo, github
) -> None:
    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    github.failures["cancelled"] = [GithubError(502, "Bad Gateway")]
    status = CreateExecutionByPlan.run(
        session, w.pr.id, payloads.pull_request(sha="9" * 40, number=w.pr.github_pr_id), w.plan.id
    )
    assert status == (202, "GitHub checks setup scheduled")
    assert [e for e in bamboo.events if e[0] != "check"] == [("stop", "PROJ-PLAN-77"), ("submit", "9" * 40)]
    new = session.scalars(select(CheckSuite).order_by(CheckSuite.id.desc())).first()
    assert setup_jobs(session)[0].args == [new.id, w.plan.id, [w.suite.id], False]
    session.refresh(w.build_job)
    assert w.build_job.state == Status.CANCELLED  # stored before the stop, so late callbacks find it closed


def test_rerun_github_error_after_start_plan_defers_the_checks_setup(session, ready, bamboo, github) -> None:
    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    github.commits = [[{"sha": "c" * 40}]]
    github.failures["cancelled"] = [httpx.ConnectError("getaddrinfo failed")]
    status = CreateExecutionByComment.run(
        session, w.pr.id, payloads.issue_comment("ci:rerun", number=w.pr.github_pr_id), w.plan.id
    )
    assert status == (201, "Starting re-run (comment)")
    assert [e for e in bamboo.events if e[0] != "check"] == [("stop", "PROJ-PLAN-77"), ("submit", "c" * 40)]
    new = session.scalars(select(CheckSuite).order_by(CheckSuite.id.desc())).first()
    job = setup_jobs(session)[0]
    assert job.args == [new.id, w.plan.id, [w.suite.id], True] and job.queue == "create_execution_by_comment"


# ---------------------------------------------------------------------------- ci:rerun comment
def test_rerun_comment_uses_last_commit_of_the_pr(session, ready, bamboo, github, slack) -> None:
    w = f.World(session)
    github.commits = [[{"sha": "a" * 40}, {"sha": "c" * 40}]]
    status = CreateExecutionByComment.run(
        session, w.pr.id, payloads.issue_comment("ci:rerun", number=w.pr.github_pr_id), w.plan.id
    )
    assert status == (201, "Starting re-run (comment)")
    new = session.scalars(select(CheckSuite).order_by(CheckSuite.id.desc())).first()
    assert new.id != w.suite.id
    assert (new.commit_sha_ref, new.author, new.re_run, new.plan_id, new.work_branch, new.merge_branch) == (
        "c" * 40,
        "bob",
        True,
        w.plan.id,
        "feature",
        "main",
    )
    assert new.bamboo_ci_ref == "PROJ-PLAN-1"
    audit = session.scalars(select(AuditRetry)).one()
    assert (audit.retry_type, audit.github_username, audit.github_id, audit.check_suite_id) == (
        "full",
        "bob",
        "777",
        new.id,
    )
    assert next(name for name in slack.names() if name != "stage_finished") == "started"  # old stages are cancelled
    queued = session.scalars(select(CiJob).where(CiJob.check_suite_id == new.id)).all()
    assert {j.name: j.state for j in queued} == {"Build job": Status.QUEUED, "Tests job": Status.QUEUED}


def test_rerun_comment_with_sha_reuses_the_old_suite_data(session, ready, bamboo, github) -> None:
    w = f.World(session)
    old = f.check_suite(session, w.pr, w.plan, sha="abcdef1234" + "0" * 30)
    status = CreateExecutionByComment.run(
        session, w.pr.id, payloads.issue_comment("ci:rerun #ABCDEF1\n", number=w.pr.github_pr_id), w.plan.id
    )
    assert status[0] == 201
    new = session.scalars(select(CheckSuite).order_by(CheckSuite.id.desc())).first()
    assert new.commit_sha_ref == old.commit_sha_ref and new.re_run and new.author == old.author
    assert github.calls_named("create")  # check runs for the new execution


def test_rerun_comment_with_short_sha_found_in_pr_commits(session, ready, github) -> None:
    w = f.World(session)
    github.commits = [[{"sha": "1234567" + "0" * 33}, {"sha": "e" * 40}]]
    CreateExecutionByComment.run(
        session, w.pr.id, payloads.issue_comment("ci:rerun #1234567", number=w.pr.github_pr_id), w.plan.id
    )
    assert (
        session.scalars(select(CheckSuite).order_by(CheckSuite.id.desc())).first().commit_sha_ref
        == "1234567" + "0" * 33
    )


def test_rerun_comment_stops_running_execution_of_the_plan(session, ready, bamboo, github) -> None:
    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    github.commits = [[{"sha": "c" * 40}]]
    CreateExecutionByComment.run(
        session, w.pr.id, payloads.issue_comment("ci:rerun", number=w.pr.github_pr_id), w.plan.id
    )
    session.refresh(w.build_job)
    assert w.build_job.state == Status.CANCELLED and "PROJ-PLAN-77" in bamboo.stopped
    new = session.scalars(select(CheckSuite).order_by(CheckSuite.id.desc())).first()
    assert new.cancelled_previous_check_suite_id == w.suite.id


def test_rerun_comment_stops_execution_whose_jobs_are_all_queued(session, ready, bamboo, github) -> None:
    w = f.World(session, statuses=(Status.QUEUED, Status.QUEUED))
    github.commits = [[{"sha": "c" * 40}]]
    CreateExecutionByComment.run(
        session, w.pr.id, payloads.issue_comment("ci:rerun", number=w.pr.github_pr_id), w.plan.id
    )
    session.refresh(w.build_job)
    assert w.build_job.state == Status.CANCELLED
    assert bamboo.events == [("stop", "PROJ-PLAN-77"), ("check", "PROJ-PLAN-77"), ("submit", "c" * 40)]
    new = session.scalars(select(CheckSuite).order_by(CheckSuite.id.desc())).first()
    assert bamboo.cancel_comments == [("PROJ-PLAN-77", new.bamboo_ci_ref)]


def test_rerun_keeps_new_check_runs_when_the_stopped_execution_reports_late(session, ready, bamboo, github) -> None:
    from netdef_ci.github.build.summary import Summary

    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    github.commits = [[{"sha": w.suite.commit_sha_ref}]]  # rerun of the same commit: same check run names
    CreateExecutionByComment.run(
        session, w.pr.id, payloads.issue_comment("ci:rerun", number=w.pr.github_pr_id), w.plan.id
    )
    session.refresh(w.build_stage)
    session.refresh(w.tests_stage)
    assert w.build_stage.state == Status.CANCELLED and w.tests_stage.state == Status.CANCELLED
    Summary(w.build_job, agent="Bamboo").build_summary()  # a late callback of the stopped Bamboo build
    for name in ("[CI] Build", "[CI] Tests"):
        assert github.by_name(name)[-1]["status"] == "queued", name


def test_rerun_without_running_execution_leaves_no_cancel_comment(session, ready, bamboo, github) -> None:
    w = f.World(session, statuses=(Status.SUCCESS, Status.SUCCESS))
    github.commits = [[{"sha": "c" * 40}]]
    CreateExecutionByComment.run(
        session, w.pr.id, payloads.issue_comment("ci:rerun", number=w.pr.github_pr_id), w.plan.id
    )
    assert bamboo.stopped == [] and bamboo.cancel_comments == []


def test_rerun_comment_without_commits_creates_nothing(session, ready, github) -> None:
    w = f.World(session)
    github.commits = []
    status = CreateExecutionByComment.run(
        session, w.pr.id, payloads.issue_comment("ci:rerun", number=w.pr.github_pr_id), w.plan.id
    )
    assert status == (404, "Failed to create a check suite")
    assert session.scalars(select(CheckSuite)).all() == [w.suite]


def test_rerun_marks_jobs_removed_from_the_plan_as_skipped_in_old_suites(session, ready, bamboo, github) -> None:
    w = f.World(session)
    github.commits = [[{"sha": w.suite.commit_sha_ref}]]
    removed = f.job(session, w.suite, w.build_stage, "Removed job", Status.FAILURE, "PROJ-PLAN-77-OLD")
    bamboo.jobs["PROJ-PLAN-77"] = [{"name": "Build job", "job_ref": "PROJ-PLAN-77-BLD", "stage": "Build"}]
    CreateExecutionByComment.run(
        session, w.pr.id, payloads.issue_comment("ci:rerun", number=w.pr.github_pr_id), w.plan.id
    )
    session.refresh(removed)
    new = session.scalars(select(CheckSuite).order_by(CheckSuite.id.desc())).first()
    assert removed.state == Status.SKIPPED and removed.check_suite_id == new.id


# ---------------------------------------------------------------------------- check_suite re-request
def test_rerun_command_copies_the_suite_linked_to_the_plan(session, ready, bamboo) -> None:
    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    status = CreateExecutionByCommand.run(
        session, w.plan.id, w.suite.id, payloads.check_suite(w.suite.commit_sha_ref, number=w.pr.github_pr_id)
    )
    assert status[0] == 200
    new = session.scalars(select(CheckSuite).order_by(CheckSuite.id.desc())).first()
    assert (
        new.id != w.suite.id
        and new.commit_sha_ref == w.suite.commit_sha_ref
        and new.re_run
        and new.plan_id == w.plan.id
    )
    assert new.bamboo_ci_ref == "PROJ-PLAN-1" and new.cancelled_previous_check_suite_id == w.suite.id
    assert "PROJ-PLAN-77" in bamboo.stopped
    assert session.scalars(select(AuditRetry)).one().retry_type == "full"


def test_rerun_command_with_unknown_suite(session, ready) -> None:
    assert CreateExecutionByCommand.run(session, 1, 9999, {})[0] == 404


def rerun_with_rocket(session, w, github, plan_id=None):
    github.reactions.append(("org/repo", 99, "rocket"))  # added by the webhook on receipt
    return CreateExecutionByComment.run(
        session,
        w.pr.id,
        payloads.issue_comment("ci:rerun", number=w.pr.github_pr_id),
        plan_id or w.plan.id,
        4242,
    )


def test_rerun_swaps_rocket_for_thumbs_up_once_bamboo_receives_the_plan(session, ready, bamboo, github) -> None:
    w = f.World(session)
    github.commits = [[{"sha": "c" * 40}]]
    events: list[str] = []
    bamboo_submit, github_up = bamboo.submit_pr_to_ci, github.comment_reaction_thumb_up
    bamboo.submit_pr_to_ci = lambda *a: events.append("submit") or bamboo_submit(*a)
    github.comment_reaction_thumb_up = lambda *a: events.append("+1") or github_up(*a)
    bamboo.running_plan = lambda _ref: events.append("running_plan") or []
    assert rerun_with_rocket(session, w, github)[0] == 201
    assert github.reactions == [("org/repo", 99, "+1")]
    assert events[:2] == ["submit", "+1"]  # before waiting for the jobs and creating the check runs


@pytest.mark.parametrize("unknown_plan", [False, True])
def test_rerun_swaps_rocket_for_thumbs_down_when_nothing_was_started(
    session, ready, bamboo, github, unknown_plan
) -> None:
    w = f.World(session)
    github.commits = [[{"sha": "c" * 40}]]
    bamboo.submit_status, bamboo.submit_text = 404, "Plan not found"
    rerun_with_rocket(session, w, github, plan_id=999_999 if unknown_plan else None)
    assert github.reactions == [("org/repo", 99, "-1")]
    [(_pr, comment, _repo)] = github.calls_named("add_comment")
    assert ("(Plan not found)" if unknown_plan else "(Failed to create CI Plan)") in comment


def test_rerun_reports_thumbs_down_when_the_job_crashes(session, ready, bamboo, github) -> None:
    w = f.World(session)
    github.commits = [[{"sha": "c" * 40}]]
    bamboo.submit_pr_to_ci = lambda *_a: (_ for _ in ()).throw(RuntimeError("boom"))
    assert rerun_with_rocket(session, w, github) == (500, "internal error")
    assert github.reactions == [("org/repo", 99, "-1")]
    [(pr_id, comment, repo)] = github.calls_named("add_comment")
    assert pr_id == w.pr.github_pr_id and repo == w.pr.repository
    assert "could not start the CI for plan" in comment and "(internal error)" in comment


def test_rerun_error_after_the_plan_started_is_not_reported_as_a_failure(
    session, ready, bamboo, github, monkeypatch
) -> None:
    w = f.World(session)
    github.commits = [[{"sha": "c" * 40}]]
    monkeypatch.setattr(CreateExecutionByComment, "ci_jobs", lambda *_a: (_ for _ in ()).throw(RuntimeError("x")))
    assert rerun_with_rocket(session, w, github) == (201, "Starting re-run (GitHub setup failed)")
    assert github.reactions == [("org/repo", 99, "+1")]
    assert github.calls_named("add_comment") == []


def test_rerun_failure_comment_errors_are_only_logged(session, ready, bamboo, github) -> None:
    w = f.World(session)
    github.commits = [[{"sha": "c" * 40}]]
    bamboo.submit_status, bamboo.submit_text = 404, "Plan not found"
    github.failures["add_comment"] = [RuntimeError("gone")]
    assert rerun_with_rocket(session, w, github) == (404, "Failed to create CI Plan")
    assert github.reactions == [("org/repo", 99, "-1")]


def test_rerun_reaction_errors_do_not_change_the_outcome(session, ready, bamboo, github) -> None:
    w = f.World(session)
    github.commits = [[{"sha": "c" * 40}]]
    github.fail_reactions = True
    assert rerun_with_rocket(session, w, github)[0] == 201


def test_rerun_does_not_create_stages_when_bamboo_rejects_the_plan(session, ready, bamboo, github) -> None:
    w = f.World(session)
    github.commits = [[{"sha": "c" * 40}]]
    bamboo.submit_status, bamboo.submit_text = 404, "Plan not found"
    stages_before = len(session.scalars(select(Stage)).all())
    status = CreateExecutionByComment.run(
        session, w.pr.id, payloads.issue_comment("ci:rerun", number=w.pr.github_pr_id), w.plan.id
    )
    assert status == (404, "Failed to create CI Plan")
    assert len(session.scalars(select(Stage)).all()) == stages_before
    cmd = CreateExecutionByCommand.run(
        session, w.plan.id, w.suite.id, payloads.check_suite(w.suite.commit_sha_ref, number=w.pr.github_pr_id)
    )
    assert cmd == (404, "Failed to create CI Plan")
    assert len(session.scalars(select(Stage)).all()) == stages_before


def test_jobs_are_awaited_while_bamboo_expands_the_plan(clients, bamboo, settings, monkeypatch) -> None:
    from netdef_ci.bamboo_ci.running_plan import wait_for_running_jobs

    monkeypatch.setattr(settings, "running_plan_wait_seconds", 60)
    answers = iter([[], [], JOBS])
    bamboo.running_plan = lambda _ref: next(answers)
    sleeps: list[float] = []
    assert wait_for_running_jobs("PROJ-PLAN-1", sleep=sleeps.append) == JOBS
    assert sleeps == [settings.running_plan_poll_seconds] * 2


def test_waiting_for_jobs_is_bounded(clients, bamboo, settings) -> None:
    from netdef_ci.bamboo_ci.running_plan import wait_for_running_jobs

    bamboo.default_jobs = []
    assert wait_for_running_jobs("PROJ-PLAN-1", sleep=lambda _s: None) == []  # wait is 0 s in the tests


def test_rerun_without_listed_jobs_creates_no_stages(session, ready, bamboo, github) -> None:
    w = f.World(session)
    github.commits = [[{"sha": "c" * 40}]]
    bamboo.default_jobs = []
    before = len(session.scalars(select(Stage)).all())
    CreateExecutionByComment.run(
        session, w.pr.id, payloads.issue_comment("ci:rerun", number=w.pr.github_pr_id), w.plan.id
    )
    assert len(session.scalars(select(Stage)).all()) == before


# ---------------------------------------------------------------------------- waiting for the previous execution
def new_commit(session, w):
    return CreateExecutionByPlan.run(
        session, w.pr.id, payloads.pull_request(sha="9" * 40, number=w.pr.github_pr_id), w.plan.id
    )


def test_new_execution_starts_right_after_bamboo_confirms_the_stop(session, ready, bamboo) -> None:
    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    assert new_commit(session, w) == (200, "Pull Request created")
    assert bamboo.events == [("stop", "PROJ-PLAN-77"), ("check", "PROJ-PLAN-77"), ("submit", "9" * 40)]


def test_new_execution_waits_while_bamboo_is_still_stopping(session, ready, bamboo, caplog) -> None:
    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    bamboo.stop_checks = 3  # still running on the first three reads
    with caplog.at_level("ERROR"):
        assert new_commit(session, w) == (200, "Pull Request created")
    assert bamboo.events == [("stop", "PROJ-PLAN-77")] + [("check", "PROJ-PLAN-77")] * 4 + [("submit", "9" * 40)]
    assert "did not confirm" not in caplog.text


def test_new_execution_starts_anyway_when_the_wait_limit_is_reached(
    session, ready, bamboo, settings, monkeypatch, caplog
) -> None:
    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    monkeypatch.setattr(settings, "execution_cancel_wait_max_seconds", 0.05)
    bamboo.stop_checks = None  # Bamboo never reports it as stopped
    with caplog.at_level("ERROR"):
        assert new_commit(session, w) == (200, "Pull Request created")
    checks = [e for e in bamboo.events if e[0] == "check"]
    assert len(checks) >= 2 and bamboo.events[-1] == ("submit", "9" * 40)
    assert "Bamboo did not confirm the stop of PROJ-PLAN-77 within" in caplog.text


def test_zero_wait_limit_starts_immediately(session, ready, bamboo, settings, monkeypatch) -> None:
    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    monkeypatch.setattr(settings, "execution_cancel_wait_max_seconds", 0)
    bamboo.stop_checks = None
    assert new_commit(session, w) == (200, "Pull Request created")
    assert bamboo.events == [("stop", "PROJ-PLAN-77"), ("check", "PROJ-PLAN-77"), ("submit", "9" * 40)]


def test_finished_previous_execution_is_neither_stopped_nor_awaited(session, ready, bamboo) -> None:
    w = f.World(session, statuses=(Status.SUCCESS, Status.SUCCESS))
    new_commit(session, w)
    assert bamboo.events == [("submit", "9" * 40)]


def test_rerun_waits_for_every_stopped_execution(session, ready, bamboo, github) -> None:
    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    github.commits = [[{"sha": "c" * 40}]]
    bamboo.stop_checks = 1
    CreateExecutionByComment.run(
        session, w.pr.id, payloads.issue_comment("ci:rerun", number=w.pr.github_pr_id), w.plan.id
    )
    assert bamboo.events == [("stop", "PROJ-PLAN-77")] + [("check", "PROJ-PLAN-77")] * 2 + [("submit", "c" * 40)]


# ---------------------------------------------------------------------------- stops Bamboo did not confirm
def test_unconfirmed_stop_is_not_reported_as_cancelled(session, ready, bamboo, github, settings, monkeypatch) -> None:
    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    monkeypatch.setattr(settings, "execution_cancel_wait_max_seconds", 0)
    bamboo.stop_checks = None
    assert new_commit(session, w) == (200, "Pull Request created")
    assert bamboo.cancel_comments == []  # the old build keeps running: no "cancelled" note on it
    session.refresh(w.build_stage)
    assert w.build_stage.state == Status.IN_PROGRESS
    new = session.scalars(select(CheckSuite).order_by(CheckSuite.id.desc())).first()
    assert new.id != w.suite.id


def test_rerun_keeps_the_checks_of_a_build_bamboo_did_not_stop(
    session, ready, bamboo, github, settings, monkeypatch
) -> None:
    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    github.commits = [[{"sha": "c" * 40}]]
    monkeypatch.setattr(settings, "execution_cancel_wait_max_seconds", 0)
    bamboo.stop_checks = None
    status = CreateExecutionByComment.run(
        session, w.pr.id, payloads.issue_comment("ci:rerun", number=w.pr.github_pr_id), w.plan.id
    )
    assert status[0] == 201
    assert bamboo.cancel_comments == []
    session.refresh(w.build_stage)
    assert w.build_stage.state == Status.IN_PROGRESS


def test_stopped_execution_is_closed_when_the_new_plan_does_not_start(session, ready, bamboo, github) -> None:
    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    bamboo.submit_status, bamboo.submit_text = 500, "boom"
    assert new_commit(session, w)[1] == "Failed to create CI Plan"
    session.refresh(w.build_stage)
    assert w.build_stage.state == Status.CANCELLED  # ChecksSetup never runs for the new one: closed here


def test_rerun_user_metadata_errors_do_not_stop_the_setup(session, ready, bamboo, github, monkeypatch) -> None:
    from netdef_ci.github.re_run import base

    w = f.World(session)
    github.commits = [[{"sha": "c" * 40}]]

    def explode(*_a, **_k):
        raise RuntimeError("github users down")

    monkeypatch.setattr(base, "sync_user_info", explode)
    status = CreateExecutionByComment.run(
        session, w.pr.id, payloads.issue_comment("ci:rerun", number=w.pr.github_pr_id), w.plan.id
    )
    assert status == (201, "Starting re-run (comment)")
    assert session.scalars(select(Stage).where(Stage.check_suite_id != w.suite.id)).all()


def test_rerun_that_did_not_start_records_no_retry(session, ready, bamboo, github) -> None:
    w = f.World(session)
    github.commits = [[{"sha": "c" * 40}]]
    bamboo.submit_status, bamboo.submit_text = 500, "boom"
    CreateExecutionByComment.run(
        session, w.pr.id, payloads.issue_comment("ci:rerun", number=w.pr.github_pr_id), w.plan.id
    )
    assert session.scalars(select(AuditRetry)).all() == []  # the ci:rerun cooldown does not apply
