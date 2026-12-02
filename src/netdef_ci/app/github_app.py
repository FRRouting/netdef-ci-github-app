#  SPDX-License-Identifier: BSD-2-Clause
#
#  app/github_app.py
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")

"""FastAPI application: routes, authentication and responses of the service."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import text

from netdef_ci import __version__
from netdef_ci.app import webhooks
from netdef_ci.helpers import metrics
from netdef_ci.helpers.config import get_settings
from netdef_ci.helpers.db import get_engine, init_engine, session_factory, session_scope
from netdef_ci.helpers.logs import Log, configure_logging
from netdef_ci.helpers.security import check_basic, is_fresh, verify_hmac
from netdef_ci.slack.running import running as running_command
from netdef_ci.slack.settings import settings as settings_command
from netdef_ci.slack.subscribe import subscribe as subscribe_command
from netdef_ci.workers import loader_workers as _loader_workers  # noqa: F401  (registers job handlers)

log = Log("github_app")
STARTED = time.time()

# Metric labels come from bounded sets (route patterns, known methods and GitHub events, else "other"), so scanners
# and forged headers cannot create new series (port of the Ruby RequestMetrics middleware).
OTHER = "other"
UNMATCHED = "unmatched"
WEBHOOK_ROUTE = "/*"
HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
GITHUB_EVENTS = frozenset({"ping", "pull_request", "check_run", "check_suite", "installation", "issue_comment"})


def route_label(request: Request) -> str:
    path = getattr(request.scope.get("route"), "path", None)
    if path is None:
        return UNMATCHED
    return WEBHOOK_ROUTE if path == "/{full_path:path}" else str(path)


def method_label(method: str) -> str:
    method = method.upper()
    return method if method in HTTP_METHODS else OTHER


def event_label(event: str) -> str:
    event = event.lower()
    return event if event in GITHUB_EVENTS else OTHER


def _text(status: int, body: str, media_type: str = "text/plain") -> Response:
    if status in (204, 304):  # Rack drops the body of these statuses
        return Response(status_code=status)
    return Response(
        content=body,
        status_code=status,
        media_type=media_type,
        headers={"content-type": f"{media_type}; charset=utf-8"},
    )


def _json_error() -> Response:
    return Response(
        content=json.dumps({"error": "Internal Server Error"}), status_code=500, media_type="application/json"
    )


class CollapseLeadingSlashes:
    """ASGI middleware: `//ping` (what `proxy_pass http://host/;` produces behind a prefix location) -> `/ping`."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] in ("http", "websocket") and scope.get("path", "").startswith("//"):
            path = "/" + scope["path"].lstrip("/")
            scope = {**scope, "path": path, "raw_path": path.encode()}
        await self.app(scope, receive, send)


def create_app(*, init_database: bool = True) -> FastAPI:
    configure_logging()
    settings = get_settings()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if settings.env == "production" and not settings.webhook_secret.get_secret_value():
            raise RuntimeError("WEBHOOK_SECRET must be set in production")
        if init_database:
            init_engine()
        metrics.cleanup_stale_metric_files()
        from anyio.to_thread import current_default_thread_limiter

        metrics.web_worker_started(int(current_default_thread_limiter().total_tokens))
        yield

    app = FastAPI(
        title="NetDEF CI GitHub App",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    app.add_middleware(CollapseLeadingSlashes)

    @app.middleware("http")
    async def observe(request: Request, call_next: Callable[[Request], Any]) -> Response:
        start = time.monotonic()
        event = request.headers.get("x-github-event")
        metrics.web_request_in_flight(1)
        try:
            response: Response = await call_next(request)
        except Exception as error:
            metrics.HTTP_SERVER_EXCEPTIONS.labels(exception=type(error).__name__).inc()
            raise
        finally:
            metrics.web_request_in_flight(-1)
        path = route_label(request)
        method = method_label(request.method)
        metrics.HTTP_REQUESTS.labels(method=method, path=path, status=str(response.status_code)).inc()
        metrics.HTTP_REQUEST_DURATION.labels(path=path).observe(time.monotonic() - start)
        metrics.HTTP_SERVER_REQUESTS.labels(code=str(response.status_code), method=method, path=path).inc()
        metrics.HTTP_SERVER_DURATION.labels(method=method, path=path).observe(time.monotonic() - start)
        if event and path == WEBHOOK_ROUTE and request.method == "POST":  # only the webhook route counts as an event
            result = "processed" if response.status_code < 400 else "error"
            metrics.GITHUB_WEBHOOK_EVENTS.labels(event=event_label(event), result=result).inc()
        return response

    def guarded(handler: Callable[[Request], Any]) -> Callable[[Request], Any]:
        """Count the exception and answer a generic 500."""

        async def wrapper(request: Request) -> Response:
            try:
                return await handler(request)  # type: ignore[no-any-return]
            except Exception as error:
                metrics.HTTP_SERVER_EXCEPTIONS.labels(exception=type(error).__name__).inc()
                metrics.APP_EXCEPTIONS.labels(**{"class": type(error).__name__, "handler": route_label(request)}).inc()
                log.error("Unhandled %s on %s: %s", type(error).__name__, request.url.path, error)
                return _json_error()

        wrapper.__name__ = handler.__name__
        return wrapper

    # ------------------------------------------------------------------ operational endpoints
    @app.get("/ping")
    async def ping() -> Response:
        return _text(200, "Pong")

    @app.get("/healthz")
    async def healthz() -> Response:
        return _text(200, json.dumps({"status": "ok", "version": __version__}), "application/json")

    @app.get("/readyz")
    @guarded
    async def readyz(request: Request) -> Response:
        def check() -> dict[str, str]:
            with session_scope() as session:
                session.execute(text("SELECT 1"))
            return {"database": "ok"}

        try:
            checks = await run_in_threadpool(check)
        except Exception as error:
            return _text(
                503, json.dumps({"status": "unavailable", "database": type(error).__name__}), "application/json"
            )
        return _text(200, json.dumps({"status": "ready", **checks}), "application/json")

    @app.get("/telemetry")
    async def telemetry() -> Response:
        engine = get_engine()
        pool = getattr(engine.pool, "status", lambda: "")()
        body = {"version": __version__, "uptime_seconds": int(time.time() - STARTED), "db_pool": pool}
        return _text(200, json.dumps(body), "application/json")

    @app.get("/metrics")
    @guarded
    async def metrics_endpoint(request: Request) -> Response:
        user, password = settings.metrics_username, settings.metrics_password
        expected = None
        if user and password is not None:
            from netdef_ci.helpers.config import Credentials

            expected = Credentials(user, password.get_secret_value())
        if not check_basic(request.headers.get("authorization"), expected):
            return _text(401, "Unauthorized")
        engine = get_engine()
        body = await run_in_threadpool(metrics.render, session_factory(), engine)
        return Response(content=body, media_type="text/plain; version=0.0.4; charset=utf-8")

    # ------------------------------------------------------------------ Bamboo callback
    @app.post("/update/status")
    @guarded
    async def update_status(request: Request) -> Response:
        raw = await request.body()
        auth = verify_hmac(
            settings.webhook_secret.get_secret_value(),
            raw,
            request.headers.get("signature") or request.headers.get("x-hub-signature-256"),
        )
        if not auth.ok:
            return _text(auth.status, auth.message, "application/json")
        payload = _parse_object(raw)
        if payload is None:
            return _text(400, "Invalid JSON payload", "application/json")
        max_age = settings.bamboo_callback_max_age_seconds
        if max_age and not is_fresh(payload.get("timestamp"), max_age, time.time()):
            log.warning("Callback with a missing or stale timestamp rejected: ref=%s", payload.get("bamboo_ref"))
            return _text(401, "Stale or missing timestamp", "application/json")
        log.info("Received event UpdateStatus: status=%s ref=%s", payload.get("status"), payload.get("bamboo_ref"))

        def work() -> tuple[int, str]:
            with session_scope() as session:
                return webhooks.process_callback(session, raw, payload, max_age)

        status, body = await run_in_threadpool(work)
        return _text(status, body, "application/json")

    # ------------------------------------------------------------------ Slack
    def slack_authorized(request: Request) -> bool:
        return check_basic(request.headers.get("authorization"), settings.slack_credentials())

    @app.post("/slack")
    @guarded
    async def slack(request: Request) -> Response:
        if not slack_authorized(request):
            return _text(401, "")
        payload = _parse_object(await request.body())
        if payload is None:
            return _text(400, "Invalid JSON payload")

        def work() -> str:
            with session_scope() as session:
                if "event" in payload:
                    return running_command(session, payload)
                return subscribe_command(session, payload)

        return _text(200, await run_in_threadpool(work), "text/html")

    @app.post("/slack/settings")
    @guarded
    async def slack_settings(request: Request) -> Response:
        if not slack_authorized(request):
            return _text(401, "")
        payload = _parse_object(await request.body())
        if payload is None:
            return _text(400, "Invalid JSON payload")

        def work() -> str:
            with session_scope() as session:
                return settings_command(session, payload)

        return _text(200, await run_in_threadpool(work), "text/html")

    # ------------------------------------------------------------------ GitHub webhooks (catch-all)
    @app.post("/{full_path:path}")
    @guarded
    async def github_webhook(request: Request) -> Response:
        raw = await request.body()
        auth = verify_hmac(
            settings.webhook_secret.get_secret_value(),
            raw,
            request.headers.get("signature") or request.headers.get("x-hub-signature-256"),
        )
        if not auth.ok:
            return _text(auth.status, auth.message)
        payload = _parse_object(raw)
        if payload is None:
            return _text(400, "Invalid JSON payload")
        event = request.headers.get("x-github-event")
        delivery = request.headers.get("x-github-delivery")
        log.info("Webhook event=%s delivery=%s", event, delivery)

        def work() -> tuple[int, str]:
            with session_scope() as session:
                return webhooks.process(session, delivery, event, payload)

        status, body = await run_in_threadpool(work)
        return _text(status, body)

    return app


def _parse_object(raw: bytes) -> dict[str, Any] | None:
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def app_factory() -> FastAPI:
    """Entry point for `uvicorn --factory netdef_ci.app.github_app:app_factory`."""
    return create_app()
