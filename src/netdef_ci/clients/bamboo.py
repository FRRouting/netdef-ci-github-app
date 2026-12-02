#  SPDX-License-Identifier: BSD-2-Clause
#
#  clients/bamboo.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""Bamboo CI REST client (port of lib/bamboo_ci/*.rb and the `GitHubApp::Request` helper)."""

from __future__ import annotations

import time
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any
from xml.sax.saxutils import escape

import httpx

from netdef_ci.clients.bamboo_auth import ServiceAccountAuth, response_summary
from netdef_ci.clients.http import Sleeper
from netdef_ci.helpers import metrics
from netdef_ci.helpers.config import Settings
from netdef_ci.helpers.logs import Log

JsonDict = dict[str, Any]

# How many times a stop is sent before leaving the wait for the stop to `wait_until_stopped`.
STOP_PLAN_ATTEMPTS = 3


class _RefuseCookies(DefaultCookiePolicy):
    """Keeps no cookie: Bamboo answers a Bearer request with a `JSESSIONID`, and sending that session back next to a
    token makes Tomcat answer every later request with `401` (only the first request of each client succeeded)."""

    def set_ok(self, cookie: object, request: object) -> bool:
        return False

    def return_ok(self, cookie: object, request: object) -> bool:
        return False


def restart_accepted(response: httpx.Response | None) -> bool:
    """Bamboo restarted the execution (BambooCi::Retry.restart!): no answer or an HTTP error means it did not."""
    return response is not None and response.is_success


def _stop_accepted(response: httpx.Response) -> bool:
    """A stop answers with a redirect to the build result; one to the login page means nothing was stopped."""
    location = response.headers.get("Location") or ""
    return response.is_success or (response.is_redirect and "login" not in location.lower())


class BambooClient:
    def __init__(
        self, settings: Settings, *, transport: httpx.BaseTransport | None = None, sleep: Sleeper = time.sleep
    ) -> None:
        self.settings = settings
        self._sleep = sleep
        # Service account, then personal access token, then username/password: Bamboo may have Basic Auth disabled.
        account = settings.bamboo_service_account()
        token = None if account else settings.bamboo_bearer_token()
        credentials = None if account or token else settings.bamboo_credentials()
        self.service_account: ServiceAccountAuth | None = None
        if account:
            self.service_account = ServiceAccountAuth(
                settings.bamboo_base_url, *account, scope=settings.bamboo_oauth_scope.strip() or None
            )
        self._auth: httpx.Auth | tuple[str, str] | None = self.service_account or (
            (credentials.username, credentials.password) if credentials else None
        )
        self._client = httpx.Client(
            base_url=settings.bamboo_base_url,
            headers={"Authorization": f"Bearer {token}"} if token else None,
            verify=settings.bamboo_verify_tls,
            timeout=settings.http_timeout_seconds,
            transport=transport,
            follow_redirects=False,
            # Tokens authenticate every request on their own; a stored session cookie only breaks them (see above).
            cookies=CookieJar(policy=_RefuseCookies()) if account or token else None,
        )
        self.log = Log("bamboo")

    # ---------------------------------------------------------------- low level
    def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        headers = dict(kwargs.pop("headers", {}))
        return self._client.request(method, url, auth=self._auth, headers=headers, **kwargs)  # type: ignore[arg-type]

    def get_json(self, url: str, params: dict[str, str] | None = None, *, with_status: bool = False) -> JsonDict | None:
        """GET returning parsed JSON, or None on any failure (network, non-JSON body). `with_status` adds the HTTP
        status as `http-status`: Bamboo's error bodies do not always carry their own `status-code`, and a refused
        credential (401/403) must not be read as a missing (stopped) build."""
        try:
            response = self._send("GET", url, params=params, headers={"Accept": "application/json"})
        except Exception as error:
            self.log.error("HTTP GET Request failed (%s: %s) for %s", type(error).__name__, error, url)
            return None
        try:
            data = response.json()
        except ValueError:
            # The status tells a missing scope (401/403) or a login redirect (302) apart from a broken body.
            self.log.error("HTTP GET %s returned HTTP %s: %s", url, response.status_code, response_summary(response))
            return None
        if response.status_code >= 400 and response.status_code != 404:
            # 404 is routine (a finished or removed result); anything else is a refusal worth seeing in the log.
            self.log.warning("HTTP GET %s returned HTTP %s: %s", url, response.status_code, response_summary(response))
        if not isinstance(data, dict):
            return None
        return {**data, "http-status": response.status_code} if with_status else data

    def _write(
        self, method: str, url: str, body: str | None = None, params: dict[str, str] | None = None
    ) -> httpx.Response | None:
        headers = {"Accept": "application/json"}
        content = None
        if body is not None:
            headers["Content-Type"] = "application/xml"
            content = body.encode()
        elif method == "PUT":
            headers["Content-Type"] = "application/xml"
        try:
            return self._send(method, url, params=params, headers=headers, content=content)
        except Exception as error:
            self.log.error("HTTP %s Request failed (%s: %s) for %s", method, type(error).__name__, error, url)
            return None

    # ---------------------------------------------------------------- api (lib/bamboo_ci/api.rb)
    def fetch_executions(self, plan: str) -> JsonDict | None:
        return metrics.track_bamboo("fetch_executions", lambda: self.get_json(f"/rest/api/latest/search/jobs/{plan}"))

    def get_status(self, ref: str) -> JsonDict | None:
        return metrics.track_bamboo(
            "get_status",
            lambda: self.get_json(f"/rest/api/latest/result/{ref}", {"expand": "stages.stage.results,artifacts"}),
        )

    def build_status(self, ref: str) -> JsonDict | None:
        """`/result/status` with its `http-status`: 200 while the build runs, 404 once it is no longer building."""
        return self.get_json(f"/rest/api/latest/result/status/{ref}", with_status=True)

    def plan_specs(self, plan_key: str) -> str | None:
        """Bamboo Specs (YAML) of a plan, or None when Bamboo does not export them; needs the VIEW_CONFIGURATION
        permission on the plan. Bamboo answers either JSON (`{"spec": {"code": "<yaml>"}}`) or the YAML itself."""

        def call() -> str | None:
            try:
                response = self._send(
                    "GET",
                    f"/rest/api/latest/plan/{plan_key}/specs",
                    params={"format": "YAML"},
                    headers={"Accept": "application/json"},
                )
            except Exception as error:
                self.log.error("Bamboo Specs of %s failed (%s: %s)", plan_key, type(error).__name__, error)
                return None
            if not response.is_success or not response.text.strip():
                self.log.warning(
                    "Bamboo did not export the Specs of %s: HTTP %s %s",
                    plan_key,
                    response.status_code,
                    response_summary(response),
                )
                return None
            try:
                data = response.json()
            except ValueError:
                return response.text
            spec = data.get("spec") if isinstance(data, dict) else None
            code = (spec.get("code") if isinstance(spec, dict) else None) or (
                data.get("code") if isinstance(data, dict) else None
            )
            if not isinstance(code, str):
                self.log.warning("Bamboo did not export the Specs of %s: %s", plan_key, response_summary(response))
                return None
            return code

        return metrics.track_bamboo("fetch_plan_specs", call)

    def submit_pr_to_ci(self, check_suite: Any, plan: Any, ci_variables: list[dict[str, str]]) -> httpx.Response | None:
        pr = check_suite.pull_request
        params = {
            "customRevision": check_suite.merge_branch or "",
            "bamboo.variable.github_repo": pr.repository,
            "bamboo.variable.github_pullreq": str(pr.github_pr_id),
            "bamboo.variable.github_branch": check_suite.merge_branch or "",
            "bamboo.variable.github_merge_sha": check_suite.commit_sha_ref,
            "bamboo.variable.github_base_sha": check_suite.base_sha_ref,
        }
        for variable in ci_variables:
            params[f"bamboo.variable.github_{variable['name']}"] = variable["value"]
        self.log.debug("Submitting plan %s (variables: %s)", plan.bamboo_ci_plan_name, sorted(params))
        return metrics.track_bamboo(
            "submit_plan",
            lambda: self._write("POST", f"/rest/api/latest/queue/{plan.bamboo_ci_plan_name}", params=params),
        )

    def add_comment_to_ci(self, key: str | None, comment: str) -> httpx.Response | None:
        body = f"<comment><content>{escape(comment)}</content></comment>"
        return metrics.track_bamboo(
            "add_comment", lambda: self._write("POST", f"/rest/api/latest/result/{key}/comment", body)
        )

    # ---------------------------------------------------------------- running plan / result / retry / stop / download
    def running_plan(self, plan_key: str | None) -> list[dict[str, str | None]]:
        """Jobs of a running plan: [{name, job_ref, stage}] (lib/bamboo_ci/running_plan.rb)."""
        resp = self.get_json(f"/rest/api/latest/result/{plan_key}", {"expand": "stages.stage.results"})
        stages = (resp or {}).get("stages", {}).get("stage") if resp else None
        if not stages:
            return []
        jobs: list[dict[str, str | None]] = []
        for stage in stages:
            for job in (stage.get("results") or {}).get("result") or []:
                jobs.append(
                    {
                        "name": (job.get("plan") or {}).get("shortName"),
                        "job_ref": job.get("key"),
                        "stage": job.get("stage"),
                    }
                )
        return jobs

    def result(self, job_key: str, expand: str = "testResults.failedTests.testResult.errors") -> JsonDict | None:
        return self.get_json(f"/rest/api/latest/result/{job_key}", {"expand": expand})

    def restart(self, plan_key: str | None) -> httpx.Response | None:
        """Restart the failed jobs of an execution; callers check `restart_accepted` on the answer."""
        return metrics.track_bamboo(
            "retry_plan",
            lambda: self._write("PUT", f"/rest/api/latest/queue/{plan_key}", params={"executeAllStages": "true"}),
        )

    def rerun(self, plan_key: str | None) -> str | None:
        resp = metrics.track_bamboo(
            "rerun_plan",
            lambda: self._write(
                "PUT",
                f"/rest/api/latest/queue/{plan_key}",
                params={"executeAllStages": "true", "orphanRemoval": "true"},
            ),
        )
        return resp.text if resp is not None else None

    def stop_job(self, job_key: str) -> httpx.Response | None:
        return metrics.track_bamboo("stop_job", lambda: self._write("DELETE", f"/rest/api/latest/queue/{job_key}"))

    def _stop_plan_request(self, bamboo_ci_ref: str | None, method: str) -> httpx.Response | None:
        headers = {"Accept": "application/json"}
        if method == "POST":
            # `X-Atlassian-Token: no-check` is the documented way for API clients to skip Bamboo's XSRF check.
            headers["X-Atlassian-Token"] = "no-check"
        try:
            response = self._send(
                method, "/build/admin/stopPlan.action", params={"planResultKey": str(bamboo_ci_ref)}, headers=headers
            )
        except Exception as error:
            self.log.error("stop_plan %s failed (%s: %s) for %s", method, type(error).__name__, error, bamboo_ci_ref)
            return None
        location = response.headers.get("Location") or ""
        if _stop_accepted(response):
            self.log.info("stop_plan %s for %s answered HTTP %s", method, bamboo_ci_ref, response.status_code)
        else:
            self.log.warning(
                "stop_plan %s for %s answered HTTP %s (Location: %s); the execution may still be running",
                method,
                bamboo_ci_ref,
                response.status_code,
                location or "-",
            )
        return response

    def _stop_plan_rest(self, bamboo_ci_ref: str) -> httpx.Response | None:
        """REST stop, for when `stopPlan.action` is refused (tokens and service accounts only authenticate on REST
        endpoints). The queue DELETE of the execution only stops it while it waits in the queue, so the DELETE is also
        sent to each of its jobs, which stops the ones already running."""
        response = self._write("DELETE", f"/rest/api/latest/queue/{bamboo_ci_ref}")
        jobs = [job["job_ref"] for job in self.running_plan(bamboo_ci_ref) if job["job_ref"]]
        for job_ref in jobs:
            self._write("DELETE", f"/rest/api/latest/queue/{job_ref}")
        self.log.info(
            "stop_plan REST for %s answered HTTP %s (%s job(s) stopped)",
            bamboo_ci_ref,
            response.status_code if response is not None else "-",
            len(jobs),
        )
        return response

    def stop_plan(self, bamboo_ci_ref: str | None) -> httpx.Response | None:
        """Stop an execution, up to STOP_PLAN_ATTEMPTS times until Bamboo reports it stopped. Each attempt sends the
        Ruby app's `GET stopPlan.action`; when Bamboo refuses it (its XSRF check answers 500), the same action as a
        `POST`; and when that is refused too (e.g. a redirect to the login page under token authentication), the stop
        through the REST API."""

        def call() -> httpx.Response | None:
            response: httpx.Response | None = None
            for attempt in range(1, STOP_PLAN_ATTEMPTS + 1):
                response = self._stop_plan_request(bamboo_ci_ref, "GET")
                if response is None or not _stop_accepted(response):
                    response = self._stop_plan_request(bamboo_ci_ref, "POST")
                if bamboo_ci_ref and (response is None or not _stop_accepted(response)):
                    response = self._stop_plan_rest(bamboo_ci_ref) or response
                if not bamboo_ci_ref or self.is_stopped(bamboo_ci_ref):
                    return response
                if attempt < STOP_PLAN_ATTEMPTS:
                    self._sleep(self.settings.execution_cancel_poll_seconds)
            self.log.warning("stop_plan for %s: still running after %s attempts", bamboo_ci_ref, STOP_PLAN_ATTEMPTS)
            return response

        return metrics.track_bamboo("stop_plan", call)

    def is_stopped(self, bamboo_ci_ref: str) -> bool:
        """True only when Bamboo reports the result as no longer active (`Finished`/`NotBuilt`) or no longer knows
        it (404). Running, queued, unknown states and errors are False."""

        def call() -> bool:
            try:
                response = self._send(
                    "GET", f"/rest/api/latest/result/{bamboo_ci_ref}", headers={"Accept": "application/json"}
                )
            except Exception as error:
                self.log.error("is_stopped failed (%s: %s) for %s", type(error).__name__, error, bamboo_ci_ref)
                return False
            if response.status_code == 404:
                return True
            if response.status_code != 200:
                return False
            try:
                data = response.json()
            except ValueError:
                return False
            state = str(data.get("lifeCycleState") or "") if isinstance(data, dict) else ""
            return state in ("Finished", "NotBuilt")

        return bool(metrics.track_bamboo("result_state", call))

    def comment_cancelled(self, check_suite: Any, new_check_suite: Any) -> None:
        new_url = f"https://{self.settings.ci_url}/browse/{new_check_suite.bamboo_ci_ref}"
        comment = f"This execution was cancelled due to a new commit or `ci:rerun` ({new_url})"
        self.add_comment_to_ci(check_suite.bamboo_ci_ref, comment)

    def download(self, url: str) -> httpx.Response | None:
        try:
            return self._send("GET", url)
        except Exception as error:
            self.log.error("Download failed (%s: %s) for %s", type(error).__name__, error, url)
            return None

    def build_log(self, url: str) -> str:
        """Last 10 lines of a build log; up to 4 attempts, 5 s apart (BambooCi::Download.build_log). A refused or
        missing log (401/403/404, a login redirect) is not retried: it will not change, and its HTML is not a log."""
        for attempt in range(4):
            response = self.download(url)
            if response is not None and not response.is_success:
                self.log.warning(
                    "Build log %s not downloaded: HTTP %s %s", url, response.status_code, response_summary(response)
                )
                return ""
            body = response.text if response is not None else ""
            if body:
                return "\n".join(body.split("\n")[-10:])
            if attempt < 3:
                self._sleep(5)
        return ""

    def close(self) -> None:
        self._client.close()
