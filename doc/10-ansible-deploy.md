# 10 — Deploy with Ansible (dev and production)

Automation lives in `deploy/ansible/`. **Nothing was run against real servers**: addresses, repository and secrets are *placeholders*
(`REPLACE_WITH_…`) and the role's `assert` aborts if they remain in the inventory.

## Overview

```
deploy/ansible/
├── ansible.cfg  .ansible-lint
├── inventories/{dev,prod_frr_public,prod_private}/
│   ├── hosts.yml                          # server address (placeholder; real lab host in prod_private)
│   └── group_vars/all/{main.yml,vault.yml.example}
├── playbooks/{deploy.yml,rollback.yml,healthcheck.yml,stop.yml,start.yml}
└── roles/
    ├── python_runtime/                    # builds CPython 3.13.18 (python.org, pinned SHA-256) in /opt/python/3.13.18, or uses the distribution's python3.13
    └── netdef_ci/                         # user, config, release, venv, migrations, systemd, health check, cleanup
```

## Inventories

| Inventory         | Environment | GitHub repository               | Bamboo plan                                                         | Notes                                                                                                      |
|-------------------|-------------|---------------------------------|---------------------------------------------------------------------|------------------------------------------------------------------------------------------------------------|
| `dev`             | development | placeholder                     | placeholder                                                         | Rehearsals before production                                                                               |
| `prod_frr_public` | production  | `FRRouting/frr` (the main FRR)  | [`FRR-PULLREQ3`](https://ci1.netdef.org/browse/FRR-PULLREQ3) on ci1 | Server address and SSH user are placeholders filled in locally                                             |
| `prod_private`    | production  | `opensourcerouting/private-frr` | see its `plans` rows                                                | Real internal lab host in `hosts.yml` (`07-design-notes.md`), distribution Python 3.13, `archive` strategy |

The inventory only deploys the application: which Bamboo plan a repository starts is a row of the `plans` table in
that instance's database (`12-adding-a-plan.md`). For `prod_frr_public` that row links `FRRouting/frr` to the plan key
`FRR-PULLREQ3`, and the GitHub App in its `vault.yml` (`vault_netdef_ci_github_apps`) must be installed on
`FRRouting/frr`.

What the role installs (Debian/Ubuntu with systemd — the current infrastructure uses `apt`; `RedHat` only has the package list, **untested**):

| Item          | Detail                                                                                                                                                                                                                                                                                                                                                                                                                               |
|---------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Service user  | `netdef-ci` (system, `nologin`, no sudo); the code is `root:root` and read-only for it                                                                                                                                                                                                                                                                                                                                               |
| Directories   | `/opt/netdef-ci/{releases/<id>,current→release}`, `/etc/netdef-ci` (0750), `/etc/netdef-ci/keys` (`.pem` keys 0640 `root:netdef-ci`), `/var/log/netdef-ci/{prd,dev}`                                                                                                                                                                                                                                                                 |
| Configuration | `/etc/netdef-ci/netdef-ci.env` (0640, secrets from the Vault), `/etc/netdef-ci/github_apps.toml`                                                                                                                                                                                                                                                                                                                                     |
| Python/venv   | `/opt/python/3.13.18` (`make altinstall`, idempotent; or `/usr/bin/python3.13` with `netdef_ci_python_system: true`) and a per-release `venv` with `pip install --only-binary=:all: -r requirements.txt`                                                                                                                                                                                                                             |
| Processes     | `netdef-ci-web.service`, `netdef-ci-worker-{q0-1,q2-3,q4-5,q6-7,q8-9,create-by-plan-{0,1},create-by-comment-{0,1},create-by-command-{0,1},retry-{0,1},timeout,topotest,poll-jobs-without-webhook,sync-pending-jobs,revert-retry-check,check-subscription-user}.service` (units no longer listed are stopped and removed), `netdef-ci.target`, timers `netdef-ci-watchdog` and `netdef-ci-pr-sync`; `Restart=always`, enabled at boot |
| Hardening     | `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp/Devices`, empty `CapabilityBoundingSet=`, `RestrictAddressFamilies`, `UMask=0027`… (`systemd-analyze security`: 3.2 OK)                                                                                                                                                                                                                                        |
| Migrations    | `python -m netdef_ci migrate` with the **new** release, before switching the `current` link (additive, compatible with the previous release)                                                                                                                                                                                                                                                                                         |
| Restart       | the `Restart netdef-ci` handler only fires when config, unit or the `current` link changes                                                                                                                                                                                                                                                                                                                                           |
| Verification  | `/readyz` (with retries), `/healthz`, `/ping`, `active` state of each unit and `check-github` (GitHub App; off with `netdef_ci_check_github: false`)                                                                                                                                                                                                                                                                                 |
| Retention     | keeps `netdef_ci_keep_releases` releases (dev 3, prod 5)                                                                                                                                                                                                                                                                                                                                                                             |

## Prerequisites

- Controller: `ansible-core` (the role declares ≥ 2.16, but it was only exercised with 2.18 `--syntax-check`, 2.19 for convergence and 2.21 for `ansible-lint` 26.x, `production` profile). Only `ansible.builtin` modules — **there are no collections to install**.
- Server: Debian/Ubuntu with systemd, SSH access with sudo, outbound access to `python.org`, PyPI and the git repository (or a code tarball), reachable PostgreSQL (database and user already created; the role does **not** provision the database), inbound port opened/reverse proxy to the service port (dev 9292, prod 4667).
- Code: git repository reachable from the server (`netdef_ci_repo_url`; optional deploy key `netdef_ci_git_key_file`) **or** a tarball (`git archive`) uploaded by Ansible.

## Values that must be filled in

| Where                                       | Variable                       | Description                                                                               |
|---------------------------------------------|--------------------------------|-------------------------------------------------------------------------------------------|
| `inventories/<env>/hosts.yml`               | `ansible_host`, `ansible_user` | server and SSH user                                                                       |
| `inventories/<env>/group_vars/all/main.yml` | `netdef_ci_repo_url`           | repository URL                                                                            |
| same                                        | `netdef_ci_version`            | tag/commit (mandatory in production)                                                      |
| same                                        | `netdef_ci_settings.CI_URL`    | Bamboo host used in links                                                                 |
| same                                        | `netdef_ci_timers`             | schedules equivalent to the current cron                                                  |
| same                                        | `netdef_ci_webhook_public_url` | public webhook URL that `check-github` expects in the App settings (empty = not compared) |
| `vault.yml` (encrypted)                     | `vault_netdef_ci_*`            | database, webhook secret (≥ 16 characters), GitHub Apps passwords and keys                |

Replay protection: the role sets `WEBHOOK_DEDUPE_TTL_SECONDS` from `netdef_ci_webhook_dedupe_ttl_seconds` (2 days) and `BAMBOO_CALLBACK_MAX_AGE_SECONDS` from `netdef_ci_bamboo_callback_max_age_seconds` (`0`). Raise the latter (for example to `300`) only after the Bamboo notification script sends the signed `timestamp` ([04](04-configuration-and-environment.md)).

## Secrets with Ansible Vault

For a new environment, `make github-app ENV=<inventory> REPO=<owner>/<repo> URL=https://<public-host>/githubcheck`
creates the GitHub App and writes its ID, key and the webhook secret into the inventory's encrypted `vault.yml`
(creating it from `vault.yml.example` when needed), and `netdef_ci_webhook_public_url` into `main.yml`; see
[13](13-github-app-setup.md#automated-setup-for-a-new-environment-recommended). The other values of the vault are
filled in by hand as below.

```bash
cd deploy/ansible
cp inventories/prod_frr_public/group_vars/all/vault.yml.example inventories/prod_frr_public/group_vars/all/vault.yml
$EDITOR inventories/prod_frr_public/group_vars/all/vault.yml        # real values, only on your machine
ansible-vault encrypt inventories/prod_frr_public/group_vars/all/vault.yml
# run with --ask-vault-pass or --vault-password-file .vault_pass (both kept out of git: see .gitignore)
```

`vault.yml` and `.vault_pass` are in `.gitignore`; only the `*.example` files (without credentials) are versioned.

## Exact commands

```bash
cd deploy/ansible

# local validations (no server)
ansible-playbook -i inventories/dev/hosts.yml  playbooks/deploy.yml --syntax-check
ansible-playbook -i inventories/prod_frr_public/hosts.yml playbooks/deploy.yml --syntax-check
ansible-playbook -i inventories/prod_private/hosts.yml playbooks/deploy.yml --syntax-check
ansible-lint

# DEVELOPMENT — branch, tag or commit of your choice
ansible-playbook -i inventories/dev/hosts.yml playbooks/deploy.yml --ask-vault-pass -e netdef_ci_version=main
ansible-playbook -i inventories/dev/hosts.yml playbooks/deploy.yml --ask-vault-pass --check --diff   # dry run

# PRODUCTION — explicit version (tag or SHA); one machine at a time (serial: 1), aborts on the first error
ansible-playbook -i inventories/prod_frr_public/hosts.yml playbooks/deploy.yml --ask-vault-pass -e netdef_ci_version=v1.0.0

# code from a tarball instead of git
git archive --format=tar.gz -o /tmp/netdef-ci.tar.gz HEAD
ansible-playbook -i inventories/dev/hosts.yml playbooks/deploy.yml --ask-vault-pass \
  -e netdef_ci_source_strategy=archive -e netdef_ci_source_archive=/tmp/netdef-ci.tar.gz -e netdef_ci_release_id=$(git rev-parse --short=12 HEAD)

# verification at any time
ansible-playbook -i inventories/prod_frr_public/hosts.yml playbooks/healthcheck.yml --ask-vault-pass
```

By default the `python_runtime` role builds CPython 3.13.18 from source. To use the interpreter packaged by the
distribution instead (Debian 13 ships Python 3.13, as in `inventories/prod_private`), set `netdef_ci_python_system: true` and
`netdef_ci_python_version: "3.13"` in the inventory: the role then only installs `python3.13`/`python3.13-venv` and
checks the version, and the venv is created with `/usr/bin/python3.13`. The project's Python line is 3.13
(`03-technical-decisions.md`), so a distribution interpreter of another line is not supported.

To only reconfigure without rebuilding Python: `--tags app`. Python is built only once (≈ 5–10 min; `python_runtime_optimizations=true` enables PGO and takes longer).

## Rollback

```bash
# go back to the previous release (history in /opt/netdef-ci/.release_history: one line per switch, stack-like)
ansible-playbook -i inventories/prod_frr_public/hosts.yml playbooks/rollback.yml --ask-vault-pass
# or to a specific release
ansible-playbook -i inventories/prod_frr_public/hosts.yml playbooks/rollback.yml --ask-vault-pass -e netdef_ci_rollback_to=<release-id>
```

The playbook switches the `current` link, restarts `netdef-ci.target` and runs the health check. The database is **not** rolled back (additive migrations). For database rollout notes, see `06-database-and-rollout.md`.

The units are **not** rendered again, so the restored release runs with the units of the newest one. Their
`ExecStart` lines must therefore name entry points that every release provides: `python -m netdef_ci <command>` for
the workers and timers, and `netdef_ci.web.app:app_factory` for the web unit, kept as a stable alias although the
application moved to `app/github_app.py` (see `07-design-notes.md`).

## Stopping the application (Ruby → Python transition)

While production moves from the Ruby application to this one, `stop.yml` is the emergency switch: if the Python
application misbehaves, stop it and let the Ruby application handle the pull requests again.

```bash
# stop every process: timers, web service, job workers (all hosts of the inventory at once)
ansible-playbook -i inventories/prod_frr_public/hosts.yml playbooks/stop.yml --ask-vault-pass
# same, but the services come back on the next reboot
ansible-playbook -i inventories/prod_frr_public/hosts.yml playbooks/stop.yml --ask-vault-pass -e netdef_ci_stop_disable=false

# start again (enables and starts the services and the enabled timers, then runs the health check)
ansible-playbook -i inventories/prod_frr_public/hosts.yml playbooks/start.yml --ask-vault-pass
```

What `stop.yml` does, in this order:

1. Stops the timers (`netdef-ci-watchdog`, `netdef-ci-pr-sync`) and any periodic task still running.
2. Stops `netdef-ci-web.service`: webhooks and Bamboo callbacks sent to this application fail from then on (GitHub
   records the delivery as failed; it can be redelivered from "Recent Deliveries").
3. Stops `netdef-ci.target` and every job worker. A worker finishes the job it is running on `SIGTERM`, so the stop
   can take up to `TimeoutStopSec=330` seconds per worker.
4. With `netdef_ci_stop_disable: true` (default) disables the target, services and timers, so a reboot does not start
   them again.
5. Fails if any service or timer is still active.

It removes nothing: the release, configuration, database rows and pending jobs (`delayed_jobs`) stay as they were.

What it does **not** do — part of the switch back to Ruby, done by hand:

- Point the GitHub App webhook URL (or the reverse proxy) and the Bamboo notification back to the Ruby application,
  and start the Ruby application's processes.
- Clean up jobs that are still pending. They run when `start.yml` starts the workers again; if the Ruby application
  handled those pull requests in the meantime, delete them before starting (they are old events by then).

`deploy.yml` re-enables the services but only (re)starts them when the configuration, a unit or the release changes;
after `stop.yml`, use `start.yml` to bring the application back.

## Idempotency

`deploy.yml` can be repeated: with no changes, `changed=0` and no restart (handlers). Releases are named after the resolved commit (12 characters); the same commit reuses the directory and the venv.

## Validations performed (without real servers)

| Check                                                                                                                                                                                                                                                           | Result                                                                                                                                                                                                              |
|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `ansible-playbook --syntax-check` (`deploy`, `rollback`, `healthcheck`; dev and prod)                                                                                                                                                                           | OK (ansible-core 2.18.18)                                                                                                                                                                                           |
| `ansible-lint` (`production` profile)                                                                                                                                                                                                                           | `0 failure(s), 0 warning(s)` in 40 files                                                                                                                                                                            |
| Convergence in a **Debian trixie container with systemd** (`deploy/ansible/tests/converge/run.sh`: podman `--privileged --systemd=always`, `local` connection inside the container, PostgreSQL in another container, `archive` strategy) — 1st run from scratch | `ok=53 changed=27 failed=0`: built Python 3.15.2, created user/directories, venv, units, applied migrations and passed the health check                                                                             |
| Idempotency: same release again                                                                                                                                                                                                                                 | `ok=44 changed=0 failed=0`                                                                                                                                                                                          |
| New release (new venv, link, history, restart) and repeat                                                                                                                                                                                                       | `changed=6` → repeat `changed=0`                                                                                                                                                                                    |
| Rollback                                                                                                                                                                                                                                                        | `ok=13 changed=3 failed=0`; link returns to the previous release and `/readyz` answers `ready`; two consecutive rollbacks walk the history like a stack                                                             |
| Stop (`stop.yml`), repeated, then start (`start.yml`), Python 3.13.18                                                                                                                                                                                           | `changed=4` → repeat `changed=0`; web, worker and watch-dog timer `inactive` and `disabled` (target included); `start.yml` `changed=2`, `/readyz` answers `ready` and the units are `active` again                  |
| Final state observed in the container                                                                                                                                                                                                                           | 5 services `active`, processes running as `netdef-ci`, venv and `/opt/python/3.15.2` with Python 3.15.2, signed ping `PONG!`, `/metrics` with Basic Auth, watch-dog timer scheduled, `systemd-analyze security` 3.2 |

The validations above were recorded with Python 3.15.2, before the switch to 3.13 (`03-technical-decisions.md`); the
convergence test now builds 3.13.18 and has not been re-run since.

Validation limitations: there was no real SSH access, real GitHub App, Bamboo or Slack; the container uses a `local` connection (it does not exercise SSH/`become`); the `RedHat` configuration and the use of `--check` on new hosts (the `--check` of the `pip`/`command` module depends on the release already existing) were not exercised. The container needed `--privileged` (rootless) because of systemd's sandbox options.

