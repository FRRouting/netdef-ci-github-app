#  SPDX-License-Identifier: BSD-2-Clause
#
#  bamboo_ci/plan_specs.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""Task list of each job of a plan, read from the plan's Bamboo Specs (YAML) export (port of BambooCi::PlanSpecs)."""

from __future__ import annotations

import re
from typing import Any

import yaml

from netdef_ci import container
from netdef_ci.helpers.logs import Log

# Top-level keys of a YAML spec that are not job definitions.
PLAN_KEYS = frozenset(
    {
        "version",
        "plan",
        "stages",
        "variables",
        "triggers",
        "branches",
        "notifications",
        "labels",
        "other",
        "dependencies",
        "plan-permissions",
        "repositories",
    }
)
_DOCUMENT_SEPARATOR = re.compile(r"^---[ \t]*$", re.MULTILINE)

JobSpecs = dict[str, dict[str, Any]]


def plan_jobs(plan_key: str) -> JobSpecs | None:
    """`{"PROJECT-PLAN-JOB": {"name": ..., "commands": [...]}}` with the text of each enabled task, or None when
    Bamboo does not give the specs (no VIEW_CONFIGURATION permission, error, invalid YAML)."""
    document = container.bamboo().plan_specs(plan_key)
    if document is None:
        return None
    try:
        return parse(plan_key, document)
    except yaml.YAMLError as error:
        Log("plan_specs").error("Bamboo Specs of %s are not valid YAML: %s", plan_key, error)
        return None


def parse(plan_key: str, document: str) -> JobSpecs:
    """An export may hold several documents (the plan, then its permissions)."""
    jobs: JobSpecs = {}
    for part in _DOCUMENT_SEPARATOR.split(document):
        spec = yaml.safe_load(part)
        if not isinstance(spec, dict):
            continue
        for name, definition in spec.items():
            if name in PLAN_KEYS or not _job_definition(definition):
                continue
            jobs[f"{plan_key}-{definition['key']}"] = {"name": name, "commands": _commands(definition)}
    return jobs


def _job_definition(definition: Any) -> bool:
    return (
        isinstance(definition, dict) and "key" in definition and ("tasks" in definition or "final-tasks" in definition)
    )


def _commands(definition: dict[str, Any]) -> list[str]:
    tasks = list(definition.get("tasks") or []) + list(definition.get("final-tasks") or [])
    return ["\n".join(_strings(task)) for task in tasks if not _disabled(task)]


def _disabled(task: Any) -> bool:
    """A task is a one-key mapping (`{"script": {...}}`); a disabled one says `enabled: false` at either level."""
    if not isinstance(task, dict):
        return False
    return task.get("enabled") is False or any(
        isinstance(value, dict) and value.get("enabled") is False for value in task.values()
    )


def _strings(value: Any) -> list[str]:
    """Every string of a task. Its description is only a label: naming a script there does not run it."""
    if isinstance(value, dict):
        return [text for key, item in value.items() if key != "description" for text in _strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    if isinstance(value, str):
        return [value]
    return []
