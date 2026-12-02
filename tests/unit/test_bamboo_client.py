#  SPDX-License-Identifier: BSD-2-Clause
#
#  test_bamboo_client.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

from __future__ import annotations

import base64

import httpx
import pytest
import respx

from netdef_ci.clients.bamboo import BambooClient
from netdef_ci.helpers.config import get_settings
from tests import factories as f

BASE = "https://127.0.0.1"


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as r:
        yield r


@pytest.fixture
def client(router) -> BambooClient:
    sleeps: list[float] = []
    c = BambooClient(get_settings(), sleep=sleeps.append)
    c.slept = sleeps  # type: ignore[attr-defined]
    return c


def test_submit_sends_branch_repo_shas_and_signature_secret(session, router, client) -> None:
    w = f.World(session)
    w.pr.repository = "org/repo"
    route = router.post(f"{BASE}/rest/api/latest/queue/PROJ-PLAN").respond(200, json={"buildResultKey": "PROJ-PLAN-9"})
    response = client.submit_pr_to_ci(w.suite, w.plan, [{"name": "signature_secret", "value": "s3 cret&x"}])
    assert response.status_code == 200
    request = route.calls.last.request
    params = dict(request.url.params)
    assert params["customRevision"] == "main"
    assert params["bamboo.variable.github_repo"] == "org/repo"
    assert params["bamboo.variable.github_pullreq"] == str(w.pr.github_pr_id)
    assert params["bamboo.variable.github_merge_sha"] == w.suite.commit_sha_ref
    assert params["bamboo.variable.github_base_sha"] == "b" * 40
    assert params["bamboo.variable.github_signature_secret"] == "s3 cret&x"  # percent-encoded on the wire
    assert request.headers["accept"] == "application/json"
    expected = "Basic " + base64.b64encode(b"bamboo:bamboopass").decode()
    assert request.headers["authorization"] == expected


def test_personal_access_token_replaces_basic_auth(router, settings, monkeypatch) -> None:
    from pydantic import SecretStr

    monkeypatch.setattr(settings, "bamboo_token", SecretStr("pat-123"))
    route = router.post(f"{BASE}/rest/api/latest/result/PROJ-1/comment").respond(200)
    BambooClient(settings).add_comment_to_ci("PROJ-1", "x")
    assert route.calls.last.request.headers["authorization"] == "Bearer pat-123"


def test_service_account_asks_for_read_trigger_and_write_scopes_by_default(router, settings, monkeypatch) -> None:
    from urllib.parse import parse_qs

    from pydantic import SecretStr

    # Bamboo 12 refuses a token request without a scope ("The provided authorization data is invalid").
    monkeypatch.setattr(settings, "bamboo_client_id", "cid")
    monkeypatch.setattr(settings, "bamboo_client_secret", SecretStr("csecret"))
    token = router.post(f"{BASE}/rest/oauth2/latest/token").respond(200, json={"access_token": "t", "expires_in": 3600})
    route = router.post(f"{BASE}/rest/api/latest/result/PROJ-1/comment").respond(200)
    BambooClient(settings).add_comment_to_ci("PROJ-1", "x")
    assert parse_qs(token.calls.last.request.content.decode())["scope"] == ["READ TRIGGER WRITE"]
    assert route.calls.last.request.headers["authorization"] == "Bearer t"


def test_comment_body_is_xml_escaped(router, client) -> None:
    route = router.post(f"{BASE}/rest/api/latest/result/PROJ-1/comment").respond(200)
    client.add_comment_to_ci("PROJ-1", "a <b> & `c`")
    assert route.calls.last.request.content == b"<comment><content>a &lt;b&gt; &amp; `c`</content></comment>"
    assert route.calls.last.request.headers["content-type"] == "application/xml"


def test_get_json_returns_none_on_errors(router, client, caplog) -> None:
    router.get(f"{BASE}/rest/api/latest/result/A-1").respond(200, text="<html>not json</html>")
    router.get(f"{BASE}/rest/api/latest/result/B-1").mock(side_effect=httpx.ConnectError("down"))
    router.get(f"{BASE}/rest/api/latest/result/C-1").respond(403, text="")
    assert client.get_status("A-1") is None
    assert client.get_status("B-1") is None
    assert client.get_status("C-1") is None
    assert "/rest/api/latest/result/C-1 returned HTTP 403: (empty body)" in caplog.text


def test_get_json_logs_json_refusals_but_not_routine_404s(router, client, caplog) -> None:
    router.get(f"{BASE}/rest/api/latest/result/D-1").respond(403, json={"message": "Required scopes: [READ]"})
    router.get(f"{BASE}/rest/api/latest/result/E-1").respond(404, json={"message": "Result E-1 not found"})
    client.get_status("D-1")
    client.get_status("E-1")
    assert "/rest/api/latest/result/D-1 returned HTTP 403: Required scopes: [READ]" in caplog.text
    assert "E-1" not in caplog.text


def test_running_plan_extracts_jobs_by_stage(router, client) -> None:
    router.get(f"{BASE}/rest/api/latest/result/PROJ-PLAN-1").respond(
        200,
        json={
            "stages": {
                "stage": [
                    {
                        "results": {
                            "result": [{"key": "PROJ-PLAN-JOB1-1", "stage": "Build", "plan": {"shortName": "Job 1"}}]
                        }
                    },
                    {
                        "results": {
                            "result": [{"key": "PROJ-PLAN-JOB2-1", "stage": "Tests", "plan": {"shortName": "Job 2"}}]
                        }
                    },
                ]
            }
        },
    )
    assert client.running_plan("PROJ-PLAN-1") == [
        {"name": "Job 1", "job_ref": "PROJ-PLAN-JOB1-1", "stage": "Build"},
        {"name": "Job 2", "job_ref": "PROJ-PLAN-JOB2-1", "stage": "Tests"},
    ]
    router.get(f"{BASE}/rest/api/latest/result/EMPTY-1").respond(200, json={})
    assert client.running_plan("EMPTY-1") == []


def test_restart_rerun_stop_and_status_endpoints(router, client) -> None:
    restart = router.put(f"{BASE}/rest/api/latest/queue/PROJ-PLAN-1").respond(200, text="ok")
    assert client.restart("PROJ-PLAN-1").status_code == 200
    assert dict(restart.calls.last.request.url.params) == {"executeAllStages": "true"}
    assert client.rerun("PROJ-PLAN-1") == "ok"
    assert dict(restart.calls.last.request.url.params) == {"executeAllStages": "true", "orphanRemoval": "true"}
    router.delete(f"{BASE}/rest/api/latest/queue/PROJ-JOB-1").respond(200)
    assert client.stop_job("PROJ-JOB-1").status_code == 200
    router.get(f"{BASE}/rest/api/latest/result/status/PROJ-PLAN-1").respond(200, json={"currentStage": "Final"})
    assert client.build_status("PROJ-PLAN-1") == {"currentStage": "Final", "http-status": 200}
    router.get(f"{BASE}/rest/api/latest/result/status/PROJ-PLAN-2").respond(404, json={"message": "gone"})
    assert client.build_status("PROJ-PLAN-2")["http-status"] == 404


def _stop_routes(router, ref: str, get_status: int = 302, post_status: int = 302, states=("Finished",)):
    get = router.get(f"{BASE}/build/admin/stopPlan.action").respond(get_status, headers={"Location": f"/browse/{ref}"})
    post = router.post(f"{BASE}/build/admin/stopPlan.action").respond(
        post_status, headers={"Location": f"/browse/{ref}"}
    )
    state = router.get(f"{BASE}/rest/api/latest/result/{ref}").mock(
        side_effect=[httpx.Response(200, json={"lifeCycleState": s}) for s in states]
    )
    return get, post, state


def test_stop_plan_sends_the_ruby_get_and_stops_when_bamboo_accepts_it(router, client, caplog) -> None:
    get, post, _ = _stop_routes(router, "PROJ-PLAN-1")
    with caplog.at_level("INFO"):
        assert client.stop_plan("PROJ-PLAN-1").status_code == 302
    assert dict(get.calls.last.request.url.params) == {"planResultKey": "PROJ-PLAN-1"}
    assert get.call_count == 1 and post.call_count == 0
    assert "stop_plan GET for PROJ-PLAN-1 answered HTTP 302" in caplog.text
    assert not any(r.levelname == "WARNING" for r in caplog.records)


def test_stop_plan_falls_back_to_post_when_the_get_is_refused(router, client, caplog) -> None:
    get, post, _ = _stop_routes(router, "PROJ-PLAN-2", get_status=500)
    with caplog.at_level("INFO"):
        assert client.stop_plan("PROJ-PLAN-2").status_code == 302
    assert get.call_count == 1 and post.call_count == 1
    # Without this header Bamboo refuses the stop as an XSRF-unsafe mutative operation.
    assert post.calls.last.request.headers["X-Atlassian-Token"] == "no-check"
    assert "X-Atlassian-Token" not in get.calls.last.request.headers
    assert "stop_plan GET for PROJ-PLAN-2 answered HTTP 500" in caplog.text
    assert "stop_plan POST for PROJ-PLAN-2 answered HTTP 302" in caplog.text


def test_stop_plan_repeats_until_bamboo_reports_the_execution_stopped(router, client) -> None:
    get, post, state = _stop_routes(router, "PROJ-PLAN-3", get_status=500, states=("InProgress", "Finished"))
    client.stop_plan("PROJ-PLAN-3")
    assert get.call_count == 2 and post.call_count == 2 and state.call_count == 2
    assert client.slept == [get_settings().execution_cancel_poll_seconds]


def test_stop_plan_gives_up_after_three_attempts(router, client, caplog) -> None:
    # Every attempt: GET and POST refused, REST stop (queue DELETE + job list) and the state check.
    states = ("InProgress",) * 6
    get, post, _ = _stop_routes(router, "PROJ-PLAN-4", get_status=500, post_status=500, states=states)
    rest = router.delete(f"{BASE}/rest/api/latest/queue/PROJ-PLAN-4").respond(500)
    with caplog.at_level("INFO"):
        assert client.stop_plan("PROJ-PLAN-4").status_code == 500
    assert get.call_count == 3 and post.call_count == 3 and rest.call_count == 3 and len(client.slept) == 2
    assert "stop_plan for PROJ-PLAN-4: still running after 3 attempts" in caplog.text


def test_stop_plan_falls_back_to_the_rest_api_and_stops_each_job(router, client, caplog) -> None:
    login = {"Location": f"{BASE}/userlogin!doDefault.action"}
    get = router.get(f"{BASE}/build/admin/stopPlan.action").respond(302, headers=login)
    post = router.post(f"{BASE}/build/admin/stopPlan.action").respond(302, headers=login)
    jobs = {"stages": {"stage": [{"results": {"result": [{"key": "PROJ-PLAN-JOB1-6"}, {"key": "PROJ-PLAN-JOB2-6"}]}}]}}
    router.get(f"{BASE}/rest/api/latest/result/PROJ-PLAN-6").mock(
        side_effect=[httpx.Response(200, json=jobs), httpx.Response(200, json={"lifeCycleState": "Finished"})]
    )
    plan = router.delete(f"{BASE}/rest/api/latest/queue/PROJ-PLAN-6").respond(204)
    job1 = router.delete(f"{BASE}/rest/api/latest/queue/PROJ-PLAN-JOB1-6").respond(204)
    job2 = router.delete(f"{BASE}/rest/api/latest/queue/PROJ-PLAN-JOB2-6").respond(204)
    with caplog.at_level("INFO"):
        assert client.stop_plan("PROJ-PLAN-6").status_code == 204
    assert get.call_count == post.call_count == plan.call_count == job1.call_count == job2.call_count == 1
    assert "stop_plan REST for PROJ-PLAN-6 answered HTTP 204 (2 job(s) stopped)" in caplog.text


def test_stop_plan_redirect_to_login_is_not_a_stop(router, client, caplog) -> None:
    login = {"Location": f"{BASE}/userlogin!doDefault.action"}
    router.get(f"{BASE}/build/admin/stopPlan.action").respond(302, headers=login)
    post = router.post(f"{BASE}/build/admin/stopPlan.action").respond(302, headers=login)
    router.get(f"{BASE}/rest/api/latest/result/PROJ-PLAN-5").respond(200, json={"lifeCycleState": "Finished"})
    rest = router.delete(f"{BASE}/rest/api/latest/queue/PROJ-PLAN-5").respond(204)
    with caplog.at_level("INFO"):
        client.stop_plan("PROJ-PLAN-5")
    assert rest.call_count == 1  # both actions refused: the REST stop is sent
    assert "PROJ-PLAN-5 answered HTTP 302 (Location: https://127.0.0.1/userlogin!doDefault.action)" in caplog.text
    assert any(r.levelname == "WARNING" for r in caplog.records)
    assert post.call_count == 1  # a GET sent to the login page is not a stop, so the POST is tried


def test_write_errors_return_none_instead_of_raising(router, client) -> None:
    router.post(f"{BASE}/rest/api/latest/queue/X").mock(side_effect=httpx.ConnectError("down"))
    assert client._write("POST", "/rest/api/latest/queue/X") is None


def test_build_log_returns_last_ten_lines_with_bounded_retries(router, client) -> None:
    lines = "\n".join(f"l{i}" for i in range(30))
    route = router.get("https://ci1.example/log")
    route.side_effect = [httpx.Response(200, text=""), httpx.Response(200, text=""), httpx.Response(200, text=lines)]
    assert client.build_log("https://ci1.example/log") == "\n".join(f"l{i}" for i in range(20, 30))
    assert client.slept == [5, 5]
    for refused in (401, 404, 500):  # an error answer is not a log, and is not retried
        route.side_effect = None
        route.respond(refused, text="<html>login</html>")
        client.slept.clear()
        assert client.build_log("https://ci1.example/log") == "" and client.slept == []
    route.side_effect = None
    route.respond(200, text="")
    client.slept.clear()
    assert client.build_log("https://ci1.example/log") == ""
    assert client.slept == [5, 5, 5]  # 4 attempts in total


def test_cancel_comment_links_the_new_execution(session, router, client) -> None:
    w = f.World(session)
    new = f.check_suite(session, w.pr, w.plan, ref="PROJ-PLAN-99")
    route = router.post(f"{BASE}/rest/api/latest/result/PROJ-PLAN-77/comment").respond(200)
    client.comment_cancelled(w.suite, new)
    assert b"https://ci.example.test/browse/PROJ-PLAN-99" in route.calls.last.request.content


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, {"lifeCycleState": "Finished"}, True),
        (200, {"lifeCycleState": "NotBuilt"}, True),
        (200, {"lifeCycleState": "InProgress"}, False),
        (200, {"lifeCycleState": "Queued"}, False),
        (404, {"message": "Result PROJ-PLAN-5 not found"}, True),
        (500, {"message": "boom"}, False),
    ],
)
def test_is_stopped_only_trusts_finished_or_removed_results(router, client, status, body, expected) -> None:
    router.get(f"{BASE}/rest/api/latest/result/PROJ-PLAN-5").respond(status, json=body)
    assert client.is_stopped("PROJ-PLAN-5") is expected


def test_is_stopped_is_false_when_bamboo_is_unreachable(router, client) -> None:
    router.get(f"{BASE}/rest/api/latest/result/PROJ-PLAN-5").mock(side_effect=httpx.ConnectTimeout("timeout"))
    assert client.is_stopped("PROJ-PLAN-5") is False


def test_plan_specs_accepts_json_or_yaml_and_reports_refusals(router, client) -> None:
    url = f"{BASE}/rest/api/latest/plan/PROJ-PLAN/specs"
    route = router.get(url)
    route.respond(200, json={"spec": {"code": "version: 2\n"}})
    assert client.plan_specs("PROJ-PLAN") == "version: 2\n"
    assert dict(route.calls.last.request.url.params) == {"format": "YAML"}
    route.respond(200, json={"code": "version: 3\n"})
    assert client.plan_specs("PROJ-PLAN") == "version: 3\n"
    route.respond(200, text="version: 2\nplan: {}\n")
    assert client.plan_specs("PROJ-PLAN") == "version: 2\nplan: {}\n"
    for refused in (httpx.Response(403, text="no VIEW_CONFIGURATION"), httpx.Response(200, json={"other": 1})):
        route.respond(refused.status_code, content=refused.content, headers=refused.headers)
        assert client.plan_specs("PROJ-PLAN") is None
    route.mock(side_effect=httpx.ConnectError("down"))
    assert client.plan_specs("PROJ-PLAN") is None
