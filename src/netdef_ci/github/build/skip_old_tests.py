#  SPDX-License-Identifier: BSD-2-Clause
#
#  github/build/skip_old_tests.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""Marks check runs of this app that no longer belong to the configured stages as skipped (Build::SkipOldTests)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from netdef_ci import container
from netdef_ci.helpers.config import get_settings
from netdef_ci.helpers.logs import Log
from netdef_ci.models import CheckSuite, Plan, StageConfiguration


class SkipOldTests:
    def __init__(self, check_suite: CheckSuite) -> None:
        self.check_suite = check_suite
        self.github = container.github(check_suite)
        session = object_session(check_suite)
        assert session is not None
        self.stages = self._current_check_run_names(session)
        self.log = Log("github_skip_old_tests")
        self.app_name = get_settings().github_app_name

    def _current_check_run_names(self, session: Session) -> set[str]:
        """Stage check runs may carry a plan suffix (`Action._stage_name`), so every configured name is kept both
        bare and with each plan of the repository: the current checks of every plan are never skipped."""
        assert self.check_suite.pull_request is not None
        plan_names = list(
            session.scalars(select(Plan.name).where(Plan.github_repo_name == self.check_suite.pull_request.repository))
        )
        names: set[str] = set()
        for name in session.scalars(select(StageConfiguration.github_check_run_name)):
            names.add(f"[CI] {name}")
            names.update(f"[CI] {name} - {plan_name}" for plan_name in plan_names)
        return names

    def skip_old_tests(self) -> None:
        assert self.check_suite.pull_request is not None
        repo = self.check_suite.pull_request.repository
        # One listing without the `status` filter returns queued, in_progress and completed runs alike.
        runs = self.github.check_runs_for_ref(repo, self.check_suite.commit_sha_ref, status=None).get("check_runs")
        seen: set[int] = set()
        for check_run in runs or []:
            if check_run["id"] in seen:
                continue
            seen.add(check_run["id"])
            self._skip(check_run)

    def _skip(self, check_run: dict) -> None:
        if (check_run.get("app") or {}).get("name") != self.app_name or check_run["name"] in self.stages:
            return
        if check_run.get("conclusion") == "skipped":
            return
        self.log.info("Skipping old test suite: %s", check_run["name"])
        self.github.skipped(
            check_run["id"], {"title": f"{check_run['name']} summary", "summary": "Old test suite, skipping..."}
        )
