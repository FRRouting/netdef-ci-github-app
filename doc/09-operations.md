# 09 — Operations: logs, health, metrics and troubleshooting

## Processes (systemd, installed by Ansible)

| Unit                                                                                                                                     | Role                                                                                                            |
|------------------------------------------------------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------------------------|
| `netdef-ci-web.service`                                                                                                                  | uvicorn (`--factory netdef_ci.web.app:app_factory`, a stable alias of `app/github_app.py`; see `10`), N workers |
| `netdef-ci-worker-q0-1`, `-q2-3`, `-q4-5`, `-q6-7`, `-q8-9`                                                                              | job workers by queue range                                                                                      |
| `netdef-ci-worker-create-by-plan-{0,1}`, `-create-by-comment-{0,1}`, `-create-by-command-{0,1}`, `-retry-{0,1}`, `-timeout`, `-topotest` | one job worker per named queue (the plan-starting queues are partitioned by PR, `EXECUTION_QUEUE_PARTITIONS=2`) |
| `netdef-ci-watchdog.timer` / `.service`                                                                                                  | `python -m netdef_ci watch-dog`                                                                                 |
| `netdef-ci-pr-sync.timer` / `.service`                                                                                                   | `python -m netdef_ci pr-bamboo-sync` (optional)                                                                 |
| `netdef-ci.target`                                                                                                                       | groups everything: `systemctl restart netdef-ci.target`                                                         |

## Background job schedule

Defaults below; the environment variable (see `04`) or Ansible variable that changes each value is in parentheses.

### Worker loop (`jobs/queue.py`)

| What                  | Interval                                                                                                                                                                                       |                                                                                               |
|-----------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------|
| Idle wait             | a worker that finds no ready job sleeps until the next `run_at` of its queues, at most **5 s** (`JOB_SLEEP_DELAY_SECONDS`); on PostgreSQL the `NOTIFY netdef_jobs` sent by `enqueue` (`<queue> | <run_at>`) wakes it at once for a job already due, or shortens its sleep to a job due earlier |
| Busy loop             | after running a job the worker polls again immediately, so a backlog drains without waiting                                                                                                    |                                                                                               |
| Run time limit / lock | **300 s** (`JOB_MAX_RUN_TIME_SECONDS`): `SIGALRM` fails the job; a lock older than that is taken over                                                                                          |                                                                                               |
| Retry back-off        | `run_at = now + 5 + attempts⁴` s, up to **5** attempts (`JOB_MAX_ATTEMPTS`), then the job is removed                                                                                           |                                                                                               |

Back-off with the defaults: 1st failure → +6 s, 2nd → +21 s, 3rd → +86 s, 4th → +261 s (≈ 4.4 min), 5th → removed
(≈ 6.2 min between the first run and the removal, plus run times). Jobs enqueued with `max_attempts=1` (the
`create_execution_by_*` and `retry_execution` jobs, which start a Bamboo plan) are removed at the first failure and never
retried. Two exceptions keep a GitHub failure from leaving a pull request without checks: `create_execution_by_plan`
enqueues itself again when GitHub authentication fails before anything was saved, and the GitHub part of a started
execution is retried as `setup_github_checks` (see `08`, "Phases of an execution").

### Delayed jobs (enqueued with a `run_at` in the future)

| Handler (queue)                                                                                   | Enqueued by                                                                                        | Runs                                                                                                                                                                                                                                                            |
|---------------------------------------------------------------------------------------------------|----------------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `create_execution_by_plan` (same name, `_<github_pr_id % N>` when partitioned)                    | PR webhook (`opened`/`synchronize`)                                                                | **+5 s** (`CREATE_EXECUTION_DELAY_SECONDS`), one job per plan; after a GitHub authentication failure (nothing saved) it is enqueued again at **+5 + attempt⁴ s**, up to `JOB_MAX_ATTEMPTS` (5)                                                                  |
| `create_execution_by_comment`, `create_execution_by_command` (same names, partitioned like above) | `ci:rerun` comment / suite re-run                                                                  | **+1 s** (`RERUN_DELAY_SECONDS`), one job per plan, `dedupe_key` `ci-command:<pull request id>`                                                                                                                                                                 |
| `setup_github_checks` (the queue of the creation job that scheduled it)                           | `create_execution_by_*` when the GitHub setup fails after the Bamboo start                         | **+10 s** (Bamboo callbacks find no CI job until it runs), then the back-off above, up to **5** attempts (`JOB_MAX_ATTEMPTS`), under the pull request lock                                                                                                      |
| `ci_job_status` (`github_pr_id % 10`)                                                             | Bamboo callback `/update/status`                                                                   | **+30 s** (`STATUS_DEBOUNCE_SECONDS`); a new callback for the same suite replaces the pending job, so the summary is rebuilt 30 s after the **last** callback of a burst                                                                                        |
| `finished_execution` (`github_pr_id % 10`)                                                        | Bamboo callback `/update/status` with `status=finished`, and `ci_job_status` when its job finished | immediately; a pending one for the same suite is replaced (one reconciliation per execution end); when Bamboo is unavailable it is retried with the back-off above                                                                                              |
| `retry_execution` (same name, partitioned like `create_execution_by_*`)                           | `ci:retry` comment / check run re-run                                                              | immediately, one attempt, under the pull request lock; `dedupe_key` `ci-command:<pull request id>` (see `CommandGuard`)                                                                                                                                         |
| `timeout_execution` (same name)                                                                   | execution start                                                                                    | **+10 min** (`TIMEOUT_CHECK_MINUTES`), then re-enqueues itself every 10 min while the suite is unfinished; a suite without updates for **2 h** (`TIMEOUT_HANG_HOURS`) is finished as *hanged* (detected 2 h–2 h 10 min after the last update)                   |
| `fetch_topotest_failures` (same name)                                                             | failed job callback without failures, a failure read from Bamboo                                   | **+5 min** (fixed); while Bamboo returns no failures it re-enqueues itself at +10 min, +15 min and +20 min (`5 × count` min), for the attempt that failed. The 4th attempt (count 4, ≈ 50 min after the callback) only queries Bamboo and stops without storing |
| `detect_jobs_without_webhook` (`poll_jobs_without_webhook`)                                       | execution start (end of the GitHub setup) and accepted `ci:retry`                                  | immediately; reads the plan's Bamboo Specs once and marks the jobs without webhook, then schedules the first poll                                                                                                                                               |
| `poll_jobs_without_webhook` (same name)                                                           | `detect_jobs_without_webhook`, then itself                                                         | **+120 s** (`JOBS_WITHOUT_WEBHOOK_POLL_SECONDS`) while a job without webhook is open, the execution runs and no newer one replaced it                                                                                                                           |
| `sync_pending_jobs` (same name)                                                                   | `/update/status` success/failure of a queued job                                                   | immediately, then **+1, +2, +3, +4 min** while Bamboo has no final result (5 reads at most)                                                                                                                                                                     |
| `revert_retry_check` (same name)                                                                  | a `ci:retry` Bamboo did not restart, when GitHub failed during the revert                          | **+60 s**; skipped when the stage or job is no longer `failure`                                                                                                                                                                                                 |
| `check_subscription_user` (same name)                                                             | `/slack` user subscription of a login not in `github_users`                                        | immediately; removes the subscription and sends a Slack DM only when GitHub answers 404                                                                                                                                                                         |

`slack_username_to_id` has a handler but nothing enqueues it today (the `console` CLI runs the task directly).

### Periodic tasks (systemd timers, `netdef_ci_timers`)

| Timer                      | Command          | Default calendar                 | Notes                                                                                 |
|----------------------------|------------------|----------------------------------|---------------------------------------------------------------------------------------|
| `netdef-ci-watchdog.timer` | `watch-dog`      | `*:0/15` (every 15 min), enabled | reconciles every suite with `queued`/`in_progress` stages via `Finished`              |
| `netdef-ci-pr-sync.timer`  | `pr-bamboo-sync` | `hourly`, **disabled**           | compares suites created between 24 h and 2 h ago with Bamboo and fixes the stale ones |

Both timers use `Persistent=true` (a run missed while the host was down happens at boot) and `RandomizedDelaySec=30`
(each run starts up to 30 s late). `single-sync <PLAN-123>` has no timer: it is run by hand.

### Waits inside a job

These sleep inside the running job and count towards the 300 s limit:

| Where                                             | Wait                                                                                               |
|---------------------------------------------------|----------------------------------------------------------------------------------------------------|
| Running plan lookup (`bamboo_ci/running_plan.py`) | polls every **3 s** (`RUNNING_PLAN_POLL_SECONDS`) for up to **60 s** (`RUNNING_PLAN_WAIT_SECONDS`) |
| Bamboo build log (`clients/bamboo.py`)            | up to 4 downloads, **5 s** apart                                                                   |
| GitHub check run completion                       | up to 3 retries after 5 s, 10 s and 15 s when the check run is not visible or not updated yet      |
| HTTP retries (`clients/http.py`)                  | `min(2^attempt, 10)` s, or the server's `Retry-After` on rate limits                               |

## Logs

- Default: stdout → journald (`journalctl -u 'netdef-ci-*' -f`, `-u netdef-ci-web`).
- `LOG_DIR` (Ansible: `/var/log/netdef-ci/prd` in production, `/var/log/netdef-ci/dev` in development,
  `netdef_ci_file_logging`): `github_app.log` and a **`pr<N>.log` per pull request** (start there to debug a PR);
  rotation via `/etc/logrotate.d/netdef-ci`.
- `github_http.log` (same directory): one line per GitHub API call, retries included, as
  `[PR <N>] <METHOD> <URL> -> <HTTP status>` (or the transport error), `WARNING` from status 400 on. `<N>` is the pull
  request that caused the call (`-` when there is none, e.g. a Slack user lookup); token requests carry the pull
  request whose call needed a new token. Use it to see which GitHub call failed: `grep '\[PR 1234\]' github_http.log`. The application rotates it at 1 GiB (`GITHUB_HTTP_LOG_MAX_BYTES`) and keeps 5 files in production and
  1 in development (`GITHUB_HTTP_LOG_FILES`); logrotate does not touch it. Without `LOG_DIR` these lines go to stdout.
- Secrets are redacted (see `04`). DEBUG level: `DEBUG=true` and restart.
- Each log line carries the component (`netdef_ci.github_update_status`, `…github_build_summary`, `…ci_job_status`, etc.).
- Execution creation failures (`pr<N>.log`, `ERROR`): `GitHub authentication failed for plan '<plan>' (attempt <n> of <max>): …; nothing was saved, retrying in <s>s`
  (`create_execution_by_plan`, before anything is written) and `GitHub setup of Check Suite <id> (<bamboo_ci_ref>) failed:
  <exception class>: <message>; scheduling setup_github_checks` (`create_execution_by_*`, after the plan started). No new
  metric: a `setup_github_checks` job that keeps failing shows in `delayed_jobs_failed` / `delayed_jobs_max_attempts_reached`
  and in `jobs.last_error`.

## Health checks

| Endpoint                                       | Use                                                                                                            |
|------------------------------------------------|----------------------------------------------------------------------------------------------------------------|
| `GET /ping`, `GET /healthz`                    | liveness                                                                                                       |
| `GET /readyz`                                  | readiness: runs `SELECT 1`; `503` if the database fails                                                        |
| `ansible-playbook … playbooks/healthcheck.yml` | readiness + liveness + state of each unit                                                                      |
| `ansible-playbook … playbooks/stop.yml`        | stops and disables every service and timer (`10`); `start.yml` reverses it                                     |
| `python -m netdef_ci check-config`             | configuration/keys/credentials/database                                                                        |
| `python -m netdef_ci check-github`             | GitHub App against the API: key, installation, repository, permissions, webhook ([13](13-github-app-setup.md)) |

## Metrics and alerts

`GET /metrics` (Basic Auth). Suggestions: `delayed_jobs_pending` growing, `delayed_jobs_locked_too_long > 0`, `delayed_jobs_max_attempts_reached > 0`, `app_exceptions_total`, `ci_job_timeout_total`, `github_notices_total{status="error"}`, `ci_jobs_without_webhook_total` (a plan whose jobs lost the GitHub Check scripts), `bamboo_api_requests_total{status="error"}`, `github_api_requests_total{status="5xx"}`, `github_check_run_update_verification_total{result="failed"}`, `ci_stages_total{status="in_progress"}` stuck.

## Troubleshooting

| Symptom                                                                    | Check / action                                                                                                                                                                                                                   |
|----------------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Webhook returns `404 Signature not found` / `401 Signatures didn't match!` | secret differs between GitHub/Bamboo and `WEBHOOK_SECRET`; proxy rewriting the body (the signature is computed over the raw body)                                                                                                |
| PR without check runs, response `422 No Plans associated…`                 | missing row in `plans` (`github_repo_name = '<org>/<repo>'`)                                                                                                                                                                     |
| Check runs do not appear; log "Github Authentication Failed"               | `GITHUB_APPS_FILE`, `.pem` path/permissions, App installed on the repository; `check-config`, then `check-github`; see [13](13-github-app-setup.md)                                                                              |
| `create_execution_by_plan` has no effect                                   | `SELECT * FROM jobs`; is its worker active? (`systemctl status 'netdef-ci-worker-create-by-plan*'`); PR log                                                                                                                      |
| Bamboo build running but the PR shows no checks                            | `grep 'GitHub setup of Check Suite' pr<N>.log`; `SELECT id, attempts, run_at, last_error FROM jobs WHERE handler = 'setup_github_checks';` the job resumes the same suite; after its last attempt the next push stops that build |
| Plan does not start: `Failed to create CI Plan` in the log (429/418/4xx)   | Bamboo concurrent build limit (429), Bamboo/`127.0.0.1` tunnel down (418), credentials                                                                                                                                           |
| Stage stuck in `in_progress`                                               | `python -m netdef_ci single-sync PROJ-PLAN-123` or wait for the `watch-dog`; check Bamboo callbacks (`/update/status`) and `signature_secret`                                                                                    |
| `jobs` with high `attempts` / `last_error`                                 | `SELECT id, handler, attempts, last_error FROM jobs WHERE attempts > 0;`                                                                                                                                                         |
| `/metrics` 401                                                             | `METRICS_USERNAME/PASSWORD` not set (inherited behavior)                                                                                                                                                                         |
| Slack silent                                                               | `SLACK_BOT_URL` and credentials; `slack_notifications_total{status="error"}`; `SLACK_BOT_VERIFY_TLS`; notifications are sent by a background thread, so look for `Slack POST failed` / `Slack outbox full` in the worker logs    |
| Metrics reset to zero after deploy                                         | `PROMETHEUS_MULTIPROC_DIR` must be local and writable by all processes                                                                                                                                                           |

Useful commands: `python -m netdef_ci purge-jobs`, `python -m netdef_ci org|user …` (console), `python -m netdef_ci migrate`.

## Checking the Bamboo connection from code

`python -m netdef_ci check-bamboo [--plan PROJ-PLAN] [--result PROJ-PLAN-123]` uses the service's own Bamboo client (same `BAMBOO_BASE_URL`, credentials and TLS setting) and issues read-only GET requests: server info, optionally a plan and an execution (with its status and job count). It prints `ok`/`FAIL` per call with the HTTP status or the connection error and exits non-zero on any failure. Run it with the service environment, e.g. `sudo -u netdef-ci bash -c 'set -a; . /etc/netdef-ci/netdef-ci.env; set +a; cd /opt/netdef-ci/current && PYTHONPATH=src venv/bin/python -m netdef_ci check-bamboo --result PROJ-PLAN-123'`.
