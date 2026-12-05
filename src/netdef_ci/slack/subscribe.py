#  SPDX-License-Identifier: BSD-2-Clause
#
#  slack/subscribe.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""Slack `/subscribe` command: subscribe to notifications of a PR or GitHub user (port of Slack::Subscribe).

A GitHub login is checked against `github_users` only: the request never waits on GitHub. A login not seen yet is
subscribed at once and checked by the `check_subscription_user` job, which removes the subscription (and tells the
Slack user) when GitHub does not know it."""

from __future__ import annotations

from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from netdef_ci.jobs import queue as jobs_queue
from netdef_ci.models import GithubUser, PullRequest, PullRequestSubscription

CHECK_QUEUE = "check_subscription_user"

UserCheck = Literal["valid", "invalid", "unknown"]


def subscribe(session: Session, payload: dict[str, Any]) -> str:
    subscription = session.scalars(
        select(PullRequestSubscription).where(
            PullRequestSubscription.slack_user_id == payload.get("slack_user_id"),
            PullRequestSubscription.rule == payload.get("rule"),
            PullRequestSubscription.target == str(payload.get("target")),
        )
    ).first()
    notification = str(payload.get("notification") or "")
    if "off" in notification:
        if subscription is not None:
            session.delete(subscription)
            session.commit()
        return "Unsubscribed"
    if subscription is not None:
        subscription.notification = notification
        session.commit()
        return "Subscription updated"
    check = _github_user_check(session, payload)
    if check == "invalid":
        return "Invalid GitHub username"
    created = PullRequestSubscription(
        rule=payload.get("rule") or "",
        target=str(payload.get("target")),
        slack_user_id=payload.get("slack_user_id") or "",
        notification=notification,
    )
    session.add(created)
    if check == "unknown":
        session.flush()
        jobs_queue.enqueue(session, CHECK_QUEUE, [created.id], queue=CHECK_QUEUE, commit=False)
    session.commit()
    return "Subscription created"


def _github_user_check(session: Session, payload: dict[str, Any]) -> UserCheck:
    if "notify" in str(payload.get("rule") or ""):
        return "valid"
    login = str(payload.get("target"))
    if session.scalars(select(GithubUser.id).where(GithubUser.github_login == login).limit(1)).first() is not None:
        return "valid"
    # The job asks GitHub through a pull request's App; without any pull request there is nobody to ask.
    if session.scalars(select(PullRequest.id).limit(1)).first() is None:
        return "invalid"
    return "unknown"
