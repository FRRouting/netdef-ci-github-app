#  SPDX-License-Identifier: BSD-2-Clause
#
#  models/topotest_failure.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""Topotest failure of a CI job (port of lib/models/topotest_failure.rb)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import ForeignKey, Index, Integer, String, delete, select, text
from sqlalchemy.orm import Mapped, Session, mapped_column

from netdef_ci.models.base import Base, BigId, _ts, _ts_updated

if TYPE_CHECKING:  # pragma: no cover
    from netdef_ci.models.ci_job import CiJob


class TopotestFailure(Base):
    __tablename__ = "topotest_failures"
    __table_args__ = (Index("index_topotest_failures_on_ci_job_id_and_attempt", "ci_job_id", "attempt"),)

    id: Mapped[int] = mapped_column(BigId, primary_key=True)
    test_suite: Mapped[str] = mapped_column(String, nullable=False)
    test_case: Mapped[str] = mapped_column(String, nullable=False)
    message: Mapped[str] = mapped_column(String, nullable=False)
    execution_time: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = _ts()
    updated_at: Mapped[datetime] = _ts_updated()
    ci_job_id: Mapped[int | None] = mapped_column(BigId, ForeignKey("ci_jobs.id"))
    # Partial retries reuse the CiJob: the attempt (`ci_jobs.retry`) whose run reported this failure.
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))

    @classmethod
    def current_attempt_of(cls, session: Session, ci_job: CiJob) -> list[TopotestFailure]:
        """Failures of the job's current attempt; the ones of earlier attempts stay for the history."""
        return list(
            session.scalars(
                select(cls).where(cls.ci_job_id == ci_job.id, cls.attempt == (ci_job.retry or 0)).order_by(cls.id)
            )
        )

    @classmethod
    def replace_for(
        cls, session: Session, ci_job: CiJob, failures: Iterable[dict[str, Any]], *, attempt: int | None = None
    ) -> None:
        """Bamboo may report the failures of an attempt more than once (callback redelivery, refetch): the latest
        report replaces the previous one of the same attempt. Does not commit."""
        attempt = (ci_job.retry or 0) if attempt is None else attempt
        session.execute(delete(cls).where(cls.ci_job_id == ci_job.id, cls.attempt == attempt))
        for failure in failures:
            session.add(
                cls(
                    ci_job_id=ci_job.id,
                    attempt=attempt,
                    test_suite=failure.get("suite") or "",
                    test_case=failure.get("case") or "",
                    message=failure.get("message") or "",
                    execution_time=int(failure.get("execution_time") or 0),
                )
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite": self.test_suite,
            "case": self.test_case,
            "message": self.message,
            "execution_time": self.execution_time,
        }
