#  SPDX-License-Identifier: BSD-2-Clause
#
#  workers/ci_job_fetch_topotest_failures.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""Stores the topotest failures of a failed CI job (port of workers/ci_job_fetch_topotest_failures.rb)."""

from __future__ import annotations

from sqlalchemy.orm import Session

from netdef_ci.github.topotest_failures.retrieve_error import retrieve_failures, schedule_fetch
from netdef_ci.helpers.db import session_scope
from netdef_ci.jobs.registry import job_handler
from netdef_ci.models import CiJob, TopotestFailure

MAX_FETCHES = 3


def fetch_topotest_failures(session: Session, ci_job_id: int, count: int, attempt: int | None = None) -> None:
    """`attempt` is the CiJob retry that failed, taken when the fetch was scheduled (jobs enqueued before it was
    passed fall back to the current one). Bamboo only keeps the latest result of a job_ref: once a ci:retry started
    another attempt it would return that attempt's failures, so a stale fetch stores nothing (checked again after the
    read, as the retry may start meanwhile)."""
    job = session.get(CiJob, ci_job_id)
    if job is None:
        raise LookupError(f"CiJob {ci_job_id} not found")
    attempt = (job.retry or 0) if attempt is None else attempt
    if _stale(session, job, attempt):
        return
    failures = retrieve_failures(job)
    if _stale(session, job, attempt) or count > MAX_FETCHES:
        return
    if not failures:
        schedule_fetch(session, job, count + 1, attempt=attempt)
        session.commit()
        return
    TopotestFailure.replace_for(session, job, failures, attempt=attempt)
    session.commit()


def _stale(session: Session, job: CiJob, attempt: int) -> bool:
    session.refresh(job, ["retry"])
    return (job.retry or 0) != attempt


@job_handler("fetch_topotest_failures")
def fetch_topotest_failures_job(ci_job_id: int, count: int, attempt: int | None = None) -> None:
    with session_scope() as session:
        fetch_topotest_failures(session, ci_job_id, count, attempt)
