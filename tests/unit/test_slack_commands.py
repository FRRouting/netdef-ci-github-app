#  SPDX-License-Identifier: BSD-2-Clause
#
#  test_slack_commands.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

from __future__ import annotations

import pytest
from sqlalchemy import select

from netdef_ci.clients.github import GithubError
from netdef_ci.enums import Status
from netdef_ci.models import GithubUser, Job, PullRequestSubscription
from netdef_ci.slack.running import running
from netdef_ci.slack.settings import settings
from netdef_ci.slack.subscribe import subscribe
from netdef_ci.workers.check_subscription_user import check_subscription_user
from tests import factories as f


def test_running_lists_prs_with_queued_or_running_jobs(session, clients) -> None:
    w = f.World(session, statuses=(Status.IN_PROGRESS, Status.QUEUED))
    f.World(session, statuses=(Status.SUCCESS, Status.SUCCESS))  # finished: not listed
    text = running(session, {"github_user": "alice", "event": {}})
    assert text.startswith("```|     PR ID     |") and text.endswith("```")
    assert f"https://github.com/org/repo/pull/{w.pr.github_pr_id}" in text
    assert text.count("\n|") == 2 + 0  # header separator + one row
    assert running(session, {"github_user": "nobody"}) == "No running PR"


def test_settings_table_and_empty_state(session) -> None:
    assert settings(session, {"slack_user_id": "U1"}) == "You don't have any subscription"
    session.add_all(
        [
            PullRequestSubscription(slack_user_id="U1", rule="notify", target="12", notification="all"),
            PullRequestSubscription(slack_user_id="U1", rule="user", target="alice", notification="errors"),
            PullRequestSubscription(slack_user_id="U2", rule="notify", target="99", notification="all"),
        ]
    )
    session.commit()
    text = settings(session, {"slack_user_id": "U1"})
    assert "| Pull Request | 12" in text and "| GitHub User  | alice" in text and "99" not in text


def test_subscribe_lifecycle(session, clients) -> None:
    payload = {"rule": "notify", "target": 12, "notification": "all", "slack_user_id": "U1"}
    assert subscribe(session, payload) == "Subscription created"
    assert subscribe(session, {**payload, "notification": "errors"}) == "Subscription updated"
    assert session.scalars(select(PullRequestSubscription)).one().notification == "errors"
    assert subscribe(session, {**payload, "notification": "off"}) == "Unsubscribed"
    assert session.scalars(select(PullRequestSubscription)).all() == []
    assert subscribe(session, {**payload, "notification": "off"}) == "Unsubscribed"


def test_known_github_user_is_subscribed_without_calling_github(session, clients, github) -> None:
    f.World(session)
    session.add(GithubUser(github_id=1, github_login="alice"))
    session.commit()
    payload = {"rule": "user", "target": "alice", "notification": "all", "slack_user_id": "U1"}
    assert subscribe(session, payload) == "Subscription created"
    assert github.calls == [] and session.scalars(select(Job)).all() == []


def test_unknown_github_user_is_subscribed_and_checked_by_a_job(session, clients, github) -> None:
    f.World(session)
    payload = {"rule": "user", "target": "ghost", "notification": "all", "slack_user_id": "U1"}
    assert subscribe(session, payload) == "Subscription created"
    assert github.calls == []  # the request never waits on GitHub
    subscription = session.scalars(select(PullRequestSubscription)).one()
    job = session.scalars(select(Job)).one()
    assert (job.handler, job.queue, job.args) == (
        "check_subscription_user",
        "check_subscription_user",
        [subscription.id],
    )


def test_subscription_of_a_login_github_does_not_know_is_removed_and_the_user_told(
    session, clients, github, slack
) -> None:
    f.World(session)
    subscribe(session, {"rule": "user", "target": "ghost", "notification": "all", "slack_user_id": "U1"})
    subscription_id = session.scalars(select(PullRequestSubscription.id)).one()
    github.missing_users.add("ghost")
    assert check_subscription_user(session, subscription_id) is False
    assert session.scalars(select(PullRequestSubscription)).all() == []
    assert slack.events == [("invalid_subscription_dm", ("ghost", "U1"))]


def test_subscription_of_an_existing_login_is_kept(session, clients, github, slack) -> None:
    f.World(session)
    subscribe(session, {"rule": "user", "target": "bob", "notification": "all", "slack_user_id": "U1"})
    subscription_id = session.scalars(select(PullRequestSubscription.id)).one()
    assert check_subscription_user(session, subscription_id) is True
    assert github.calls_named("user_exists") == [("bob",)] and slack.events == []
    assert session.scalars(select(PullRequestSubscription)).one().target == "bob"


def test_github_error_keeps_the_subscription_and_lets_the_job_retry(session, clients, github, slack) -> None:
    f.World(session)
    subscribe(session, {"rule": "user", "target": "bob", "notification": "all", "slack_user_id": "U1"})
    subscription_id = session.scalars(select(PullRequestSubscription.id)).one()
    github.failures["user_exists"] = [GithubError(502, "bad gateway")]
    with pytest.raises(GithubError):
        check_subscription_user(session, subscription_id)
    assert session.scalars(select(PullRequestSubscription)).one().target == "bob" and slack.events == []


def test_check_of_a_subscription_removed_meanwhile_does_nothing(session, clients, github) -> None:
    assert check_subscription_user(session, 12345) is False
    assert github.calls == []


def test_check_keeps_the_subscription_when_no_pull_request_is_left_to_ask(session, clients, github) -> None:
    session.add(PullRequestSubscription(rule="user", target="bob", slack_user_id="U1", notification="all"))
    session.commit()
    subscription_id = session.scalars(select(PullRequestSubscription.id)).one()
    assert check_subscription_user(session, subscription_id) is True
    assert github.calls == []


def test_user_rule_without_any_repository_is_invalid(session, clients) -> None:
    payload = {"rule": "user", "target": "alice", "notification": "all", "slack_user_id": "U1"}
    assert subscribe(session, payload) == "Invalid GitHub username"
