#  SPDX-License-Identifier: BSD-2-Clause
#
#  github/build/webhook_detector.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""Tells whether a Bamboo job calls back `/update/status`, from the task list of its plan's Bamboo Specs
(port of Github::Build::WebhookDetector)."""

from __future__ import annotations

import re
from typing import Any

from netdef_ci.bamboo_ci.plan_specs import JobSpecs, plan_jobs
from netdef_ci.helpers import metrics
from netdef_ci.helpers.logs import Log
from netdef_ci.models import CheckSuite

UPDATE_SCRIPT = "ci/github_checks/in_progress.sh"
COMPLETE_SCRIPT = "ci/github_checks/complete.sh"
_BUILD_NUMBER = re.compile(r"-\d+$")


class WebhookDetector:
    """A job must run both GitHub Check scripts; Checkout Code only needs the complete one (`UpdateStatus` accepts its
    result without an in_progress callback). The specs are read once per detector (one Bamboo call per execution)."""

    def __init__(self, check_suite: CheckSuite) -> None:
        self.check_suite = check_suite
        self.log = Log("github_build_action")
        self._specs: JobSpecs | None = None
        self._loaded = False

    @property
    def plan_key(self) -> str | None:
        ref = self.check_suite.bamboo_ci_ref
        return _BUILD_NUMBER.sub("", ref) if ref else None

    def webhook(self, name: str, job_ref: str | None) -> bool:
        """A job the specs do not describe (specs unavailable, job added later) keeps the callback behaviour."""
        definition = self._find(name, job_ref)
        if definition is None:
            return True
        required = [COMPLETE_SCRIPT] if re.search("checkout", name or "", re.I) else [UPDATE_SCRIPT, COMPLETE_SCRIPT]
        missing = [script for script in required if not any(script in command for command in definition["commands"])]
        if not missing:
            return True
        self.log.warning("Job %s (%s) has no webhook: missing %s", job_ref, name, ", ".join(missing))
        metrics.CI_JOBS_WITHOUT_WEBHOOK.labels(plan=self.plan_key or "unknown").inc()
        return False

    def _find(self, name: str, job_ref: str | None) -> dict[str, Any] | None:
        specs = self._load()
        if specs is None:
            return None
        # CiJob.job_ref is the job result key (PROJECT-PLAN-JOB-<build number>).
        found = specs.get(_BUILD_NUMBER.sub("", job_ref or ""))
        return found or next((entry for entry in specs.values() if entry["name"] == name), None)

    def _load(self) -> JobSpecs | None:
        if not self._loaded:
            self._loaded = True
            self._specs = plan_jobs(self.plan_key) if self.plan_key else None
            if self._specs is None:
                self.log.warning("No Bamboo Specs for %s: every job keeps the webhook behaviour", self.plan_key)
        return self._specs
