#  SPDX-License-Identifier: BSD-2-Clause
#
#  workers/check_subscription_user.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""Checks on GitHub the login of a Slack subscription created by `/slack` (`slack/subscribe.py`) for a user not in
`github_users` yet. No Ruby counterpart: Ruby asked GitHub inside the request."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from netdef_ci import container
from netdef_ci.helpers.db import session_scope
from netdef_ci.helpers.logs import Log
from netdef_ci.jobs.registry import job_handler
from netdef_ci.models import PullRequest, PullRequestSubscription

log = Log("slack_subscribe")


def check_subscription_user(session: Session, subscription_id: int) -> bool:
    """Returns False when the subscription was removed. Only a 404 from GitHub removes it: any other GitHub error
    raises, so the job is retried (a read, safe to repeat)."""
    subscription = session.get(PullRequestSubscription, subscription_id)
    if subscription is None:
        return False  # unsubscribed in the meantime
    # A login lookup (`/users/<login>`) is not tied to a repository: one call through the most recent pull request's
    # App is enough (the client already falls back to the other Apps when that one cannot authenticate).
    pr = session.scalars(select(PullRequest).order_by(PullRequest.id.desc()).limit(1)).first()
    if pr is None:
        return True
    if container.github(pr.last_check_suite()).user_exists(subscription.target):
        return True
    login, slack_user_id = subscription.target, subscription.slack_user_id
    log.warning("Subscription %s removed: GitHub user '%s' not found", subscription_id, login)
    session.delete(subscription)
    session.commit()
    container.slack().invalid_subscription_dm(login, slack_user_id)
    return False


@job_handler("check_subscription_user")
def check_subscription_user_job(subscription_id: int) -> None:
    with session_scope() as session:
        check_subscription_user(session, subscription_id)
