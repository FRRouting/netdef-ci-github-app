#  SPDX-License-Identifier: BSD-2-Clause
#
#  test_jobs_without_webhook.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from netdef_ci.bamboo_ci import plan_specs
from netdef_ci.enums import Status
from netdef_ci.github.build import jobs_without_webhook as jww
from netdef_ci.github.build.webhook_detector import WebhookDetector
from netdef_ci.helpers.db import utcnow
from netdef_ci.models import CiJob, Job
from netdef_ci.workers.poll_jobs_without_webhook import detect_jobs_without_webhook_job, poll_jobs_without_webhook_job
from tests import factories as f

SPECS = """---
version: 2
plan:
  project-key: PROJ
  key: PLAN
  name: plan
stages:
  - Build:
      jobs: [Build job]
Build job:
  key: BLD
  tasks:
    - checkout
    - script:
        description: runs ci/github_checks/in_progress.sh (only a label)
        scripts:
          - ./build.sh
    - script:
        enabled: false
        scripts:
          - ci/github_checks/in_progress.sh
  final-tasks:
    - script:
        scripts:
          - ci/github_checks/complete.sh
Tests job:
  key: TST
  tasks:
    - script:
        scripts:
          - ci/github_checks/in_progress.sh
          - make check
  final-tasks:
    - script: ci/github_checks/complete.sh
Checkout Code:
  key: CHK
  tasks:
    - script: ci/github_checks/complete.sh
---
version: 2
plan:
  key: PROJ-PLAN
plan-permissions:
  - users: [admin]
"""


# ---------------------------------------------------------------------------- Bamboo Specs
def test_specs_keep_the_commands_of_enabled_tasks_only() -> None:
    jobs = plan_specs.parse("PROJ-PLAN", SPECS)
    assert set(jobs) == {"PROJ-PLAN-BLD", "PROJ-PLAN-TST", "PROJ-PLAN-CHK"}
    build = jobs["PROJ-PLAN-BLD"]
    assert build["name"] == "Build job"
    assert not any("in_progress.sh" in command for command in build["commands"])  # disabled or only a description
    assert any("complete.sh" in command for command in build["commands"])


def test_unavailable_or_invalid_specs_are_none(clients, bamboo) -> None:
    assert plan_specs.plan_jobs("PROJ-PLAN") is None
    bamboo.specs["PROJ-PLAN"] = "key: [unclosed"
    assert plan_specs.plan_jobs("PROJ-PLAN") is None
    bamboo.specs["PROJ-PLAN"] = SPECS
    assert "PROJ-PLAN-TST" in plan_specs.plan_jobs("PROJ-PLAN")


def test_detector_requires_both_scripts_except_for_checkout(session, clients, bamboo) -> None:
    w = f.World(session)
    bamboo.specs["PROJ-PLAN"] = SPECS
    detector = WebhookDetector(w.suite)
    assert detector.plan_key == "PROJ-PLAN"
    assert detector.webhook("Build job", "PROJ-PLAN-BLD-77") is False
    assert detector.webhook("Tests job", "PROJ-PLAN-TST-77") is True
    assert detector.webhook("Checkout Code", None) is True  # found by name; needs only complete.sh
    assert detector.webhook("Added later", "PROJ-PLAN-NEW-77") is True  # not in the specs: keeps the callbacks


def test_detector_without_specs_keeps_every_job(session, clients, bamboo) -> None:
    w = f.World(session)
    calls: list[str] = []
    bamboo.plan_specs = lambda key: calls.append(key)  # returns None
    detector = WebhookDetector(w.suite)
    assert detector.webhook("Build job", "PROJ-PLAN-BLD-77") and detector.webhook("Tests job", None)
    assert calls == ["PROJ-PLAN"]  # read once per detector


# ---------------------------------------------------------------------------- detection and polling chain
def _without_webhook_world(session, bamboo):
    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    w.build_job.job_ref = "PROJ-PLAN-BLD-77"
    w.tests_job.job_ref = "PROJ-PLAN-TST-77"
    session.commit()
    bamboo.specs["PROJ-PLAN"] = SPECS
    return w


def _chain(session, handler):
    return session.scalars(select(Job).where(Job.handler == handler)).all()


def test_detection_marks_jobs_and_starts_the_polling_chain(session, clients, bamboo, settings) -> None:
    w = _without_webhook_world(session, bamboo)
    jww.detect_later(session, w.suite)
    jww.detect_later(session, w.suite)  # one waiting detection per execution
    [detect] = _chain(session, jww.DETECT)
    assert (detect.queue, detect.args, detect.dedupe_key) == (jww.QUEUE, [w.suite.id], f"suite-{w.suite.id}")
    detect_jobs_without_webhook_job(w.suite.id)
    session.expire_all()
    assert session.get(CiJob, w.build_job.id).webhook is False
    assert session.get(CiJob, w.tests_job.id).webhook is True
    [poll] = _chain(session, jww.POLL)
    delay = poll.run_at - utcnow()
    assert timedelta(seconds=settings.jobs_without_webhook_poll_seconds - 10) < delay
    jww.schedule(session, w.suite)  # already waiting
    assert len(_chain(session, jww.POLL)) == 1


def test_detection_of_an_unknown_suite_does_nothing(session, clients) -> None:
    jww.detect(session, 424242)
    jww.poll(session, 424242)
    assert session.scalars(select(Job)).all() == []


def test_poll_moves_the_job_and_stops_once_nothing_is_open(session, clients, bamboo, github) -> None:
    w = _without_webhook_world(session, bamboo)
    w.build_job.webhook = False
    w.build_job.status = Status.QUEUED
    session.commit()
    bamboo.job_results["PROJ-PLAN-BLD-77"] = {"lifeCycleState": "InProgress"}
    poll_jobs_without_webhook_job(w.suite.id)
    session.expire_all()
    assert session.get(CiJob, w.build_job.id).state == Status.IN_PROGRESS
    assert len(_chain(session, jww.POLL)) == 1  # the chain goes on
    assert session.scalars(select(Job).where(Job.handler == "ci_job_status")).all()  # the summary is refreshed

    session.execute(Job.__table__.delete())
    session.commit()
    bamboo.job_results["PROJ-PLAN-BLD-77"] = {
        "lifeCycleState": "Finished",
        "state": "Failed",
        "buildCompletedTime": utcnow().isoformat(),
    }
    jww.poll(session, w.suite.id)
    session.expire_all()
    assert session.get(CiJob, w.build_job.id).state == Status.FAILURE
    assert _chain(session, "fetch_topotest_failures")  # same follow-up as a failure callback
    assert _chain(session, jww.POLL) == []  # no job without webhook is open any more


def test_poll_ignores_unfinished_results_and_survives_errors(session, clients, bamboo, github) -> None:
    w = _without_webhook_world(session, bamboo)
    w.build_job.webhook = False
    session.commit()
    bamboo.job_results["PROJ-PLAN-BLD-77"] = {"lifeCycleState": "InProgress"}  # already in progress: no change
    jww.poll(session, w.suite.id)
    assert session.scalars(select(Job).where(Job.handler == "ci_job_status")).all() == []

    def explode(*_a, **_k):
        raise RuntimeError("bamboo down")

    bamboo.result = explode
    jww.poll(session, w.suite.id)
    assert len(_chain(session, jww.POLL)) == 1  # rescheduled whatever happened

    def broken(*_a, **_k):
        raise RuntimeError("broken")

    session.execute(Job.__table__.delete())
    session.commit()
    original = jww.JobsWithoutWebhook.poll
    jww.JobsWithoutWebhook.poll = broken
    try:
        jww.poll(session, w.suite.id)
    finally:
        jww.JobsWithoutWebhook.poll = original
    assert len(_chain(session, jww.POLL)) == 1


def test_a_newer_execution_ends_the_chain(session, clients, bamboo) -> None:
    w = _without_webhook_world(session, bamboo)
    w.build_job.webhook = False
    session.commit()
    assert jww.pollable(session, w.suite)
    f.check_suite(session, w.pr, w.plan, ref="PROJ-PLAN-78")
    assert not jww.pollable(session, w.suite)
    jww.schedule(session, w.suite)
    assert _chain(session, jww.POLL) == []
