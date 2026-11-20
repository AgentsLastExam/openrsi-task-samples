# Ephemeral Task Agent Runner Pool

The W2 supervisor allocates queued `discussion-task-worker.yml` agent jobs to
login-authenticated slots 1–3 first, then API-authenticated slots 4–6. At most
six jobs have reservations; additional jobs wait. Whenever a login slot becomes
free, the next unassigned job uses it even if API slots are still busy.

This is concurrency overflow, not model-provider failover. Codex login,
quota, provider, or scientific task failures do not move a job to another
backend. The chosen backend applies to all six phase homes for the entire
job. Temporary GitHub failures have a separate recovery policy below.
Discussion concurrency and the GitHub-hosted publisher are unchanged.

Every runner registers outbound with `self-hosted,Linux,X64,rsi-task-worker`
and the reserved job's `rsi-task-run-<run_id>-<run_attempt>` label. No inbound
SSH or VPN route is needed. Containers start on demand and exit after one job;
zero online runners while idle is normal. The supervisor builds the image
once, polls active worker runs every 15 seconds, and only fetches jobs for
those runs and its current assignments. GitHub subprocesses time out after
30 seconds. Polling errors preserve reservations and log the endpoint plus
the GitHub error or timeout. Process exit or absence from the active-run list
does not establish job completion; the exact job endpoint does.

## W2-local configuration

Before reserving or starting a new job, the supervisor checks the filesystem
containing Docker's actual `DockerRootDir` and the archive/recovery filesystem.
New jobs stay queued when Docker has less than 20 GiB available, archive/recovery
has less than 1 GiB available, or either has fewer than 10,000 free inodes.
The checks exclude root-only reserved blocks. Already running jobs continue;
queue allocation resumes automatically after space is restored. Override the
Docker threshold with `--minimum-free-gib` on the supervisor command if needed.
This is a launch guard, not a per-job disk quota or a guarantee that running
jobs cannot exhaust their shared storage.

For an `ENOSPC` failure, inspect both `df -h` and `df -i` for the Docker and
archive/recovery filesystems before retrying a task. Reclaim unused Docker
build cache or other confirmed disposable data on the full host filesystem,
or expand/migrate that filesystem. Preserve `runner-runs/recovery/` and task
outputs. Merely rerunning a failed task while the host is full repeats the
failure. Deploy this supervisor change after the active jobs drain, using the
service rollout procedure below.

Use three independent file-backed Codex logins at
`/home/nsl/.codex-rsi-task-worker/slot-{1,2,3}/auth.json`. Auth files must be
distinct regular files owned by `nsl`, mode `0600`; do not reuse an inode,
symlink, or W2's default interactive Codex login. Do not run interactive Codex
with any slot's writable login while the pool is active.

API credentials use three additional files at
`/home/nsl/.codex-rsi-task-worker/slot-{4,5,6}/auth.json`. Run this bootstrap
locally as `nsl` before deployment. It prompts without echo, refuses to
overwrite existing auth files, and never puts the key in shell history,
arguments, or output. The three files are independent even when one API
account supplies the credential. Rotate existing credentials only after drain
and stop, using your local secret-management procedure.

```bash
python3 - <<'PY'
import getpass
import json
import os
from pathlib import Path

root = Path('/home/nsl/.codex-rsi-task-worker')
root.mkdir(mode=0o700, parents=True, exist_ok=True)
paths = [root / f'slot-{slot}' / 'auth.json' for slot in (4, 5, 6)]
if any(path.exists() or path.is_symlink() for path in paths):
    raise SystemExit('An API auth file already exists; nothing was written.')
key = getpass.getpass('API key: ')
if not key.strip():
    raise SystemExit('Empty API key; nothing was written.')
for path in paths:
    path.parent.mkdir(mode=0o700, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        json.dump({'OPENAI_API_KEY': key}, stream)
        stream.write('\n')
PY
```

Install the nonsecret provider template, then edit its placeholder URL locally
to the API service's Responses-compatible base URL. Copy the complete supplied
base URL verbatim; do not append `/v1` automatically. Do not put credentials in
the URL or TOML. From the reviewed checkout:

```bash
cd /home/nsl/Yuetai/RSI_server/RSI-Skills
install -m 0644 runner/api-provider.example.toml \
  /home/nsl/.codex-rsi-task-worker/api-provider.toml
${EDITOR:-vi} /home/nsl/.codex-rsi-task-worker/api-provider.toml
```

The file explicitly selects `model_provider = "rsi-api"`, defines
`[model_providers.rsi-api]` with a placeholder such as
`base_url = "https://api.example.invalid/v1"`, and requires
`wire_api = "responses"` and `requires_openai_auth = true`. It is mounted
read-only at `/run/rsi-codex/provider.toml`; each API slot's auth is mounted
writable at `/run/rsi-codex/auth.json`. Mode `0644` lets the unprivileged
runner read the provider file. The workflow composes it with the repository's
permission profiles once, then installs the resulting config into all six
phase homes. Login slots do not receive the provider override. The workflow
selects `gpt-6-astra` with `xhigh` effort for both login slots 1–3 and API slots
4–6. All six phases of a job use
the same selected pair; live web access and the login-first queue are unchanged.
The shared runner image pins Codex CLI `0.156.0` for both backends.

To change only the API service URL, edit `base_url` in the existing
`/home/nsl/.codex-rsi-task-worker/api-provider.toml`; preserve the other fields
and its `0644` permissions. New API runner jobs read this file when composing
their Codex configuration. No code pull, image rebuild, or service restart is
required for this URL-only change. Jobs that already composed their config
retain the old URL; let them finish before retiring the old endpoint. Login
slots 1–3 and all six auth files are unaffected.

The model and reasoning effort are selected by the GitHub worker workflow,
not the host service. With Codex CLI `0.156.0` already deployed, updating that
selection takes effect for runs started with the updated workflow; it does
not require another W2 restart.

The pool-level lock prevents a second supervisor with the same archive root;
each slot also has its own lock and archive directory under
`/home/nsl/Yuetai/RSI_server/runner-runs/slot-N`. Run only one W2 supervisor
for this worker queue, with the checked-in archive root. Stable host-and-slot
identities are used for container cleanup and runner registration. The pool
stops the launcher process group and removes the exact container before
releasing or retrying a slot; stopping the Docker client alone is insufficient.
Systemd additionally cleans the six exact `rsi-task-worker-NSL-W2-slot-N`
names before startup and after shutdown.

The other host mounts are the slot archive directory for QA evidence and
redacted operational logs, and shared recovery checkpoints at `/rsi-recovery`.
Authoritative task output remains in private `RSI-Task-State`; the local
checkpoint preserves completed work while GitHub is unavailable. Containers
get no host Docker socket. Passwordless sudo is
limited to the disposable runner namespace; the Agent has no sudo rule.
The launcher grants capabilities and unconfined outer seccomp/AppArmor to
allow the setuid `bubblewrap` helper to create the inner Codex sandbox.
Repository permission profiles deny shell reads below `/run/rsi-codex`.
Do not add host mounts or run this image outside the checked-in launcher.

## GitHub outage recovery

Discussion automation retries temporary GitHub API and git failures after
1, 5, 10, 30, and 60 seconds. If these attempts fail, the supervisor schedules
another attempt after 10 minutes, then 20 minutes, 1 hour, and 2 hours,
repeating the 2-hour interval within a fixed 24-hour window from the first
failure. GitHub's `Retry-After` and rate-limit reset may require a longer wait.
Long waits do not reserve a runner slot. Cancelled, superseded, permission,
configuration, model-service, and scientific failures are not blindly retried.
An explicit GitHub-hosted runner allocation failure is recoverable even when
GitHub labels the unstarted job cancelled; a manual cancellation stays stopped.
Temporary dependency-download failures in the publisher's pinned Harness
environment use the same fixed recovery window.

The supervisor recovers failed jobs, not successful agent jobs. A completed
worker result is checkpointed before the State write and reused only after
fresh Discussion and State checks; newer feedback or a reset invalidates old
work. Lost responses are reconciled before repeating writes. GitHub-hosted
rubric results already posted for the same proposal are reused; an unposted
result can require another review because that runner's files are temporary.

Each recovery episode sends one retrying notice and, if needed, one exhausted
notice. Notification failures are retried separately from successful task
work. The normal queued comment still means submission was accepted, not that
all six slots are occupied. Waiting for a contributor answer is not an outage:
it releases the slot, has no 24-hour deadline, and a new `/task <answer>` joins
the ready queue using the saved context.

Recovery metadata is stored in `runner-runs/recovery/ledger.json`, separately
from the shared `runner-runs/recovery/checkpoints/` payloads. Keep this directory
across restarts and include it in private server backups; deleting it loses
retry deadlines and unpushed results. The supervisor creates it automatically.
On first enablement it adopts new runs and runs observed queued or active,
not the entire historical failed-run backlog. A restart preserves existing
episodes and does not start their 24-hour clock again.

## Model and Codex updates

For the login/API model split and Codex CLI upgrade, only `RSI-Skills` changes.
Pause new submissions and dispatches while deploying. Wait for queued and
running jobs to finish, then stop the W2 service, pull the updated `main`, and
start it again. The supervisor rebuilds the runner image at startup.
Restarting without pulling does not install the new pinned CLI.

```bash
systemctl --user stop rsi-task-worker.service
cd /home/nsl/Yuetai/RSI_server/RSI-Skills
git pull --ff-only
systemctl --user start rsi-task-worker.service
systemctl --user status rsi-task-worker.service --no-pager
journalctl --user -u rsi-task-worker.service -n 100 --no-pager
```

Run each command only after the previous one succeeds; leave the service
stopped if pulling fails. No service-file reinstall, credential bootstrap, or
changes to the six `auth.json` files or `api-provider.toml` are needed. Do not
remove `runner-runs/recovery/`. Verify a login job and an API job after the
upgrade; upgrading the CLI does not grant model access to an account.

## Coordinated deployment

The supervisor and its runner image must build and start successfully before
per-Discussion 24-hour recovery is available; cold Docker builds and one-time
deployment bootstrap are prerequisites, not part of that retry cycle.

The workflow label and queue-aware supervisor must be deployed together.
First arrange a quiet window for Discussion submissions and manual dispatches,
and drain every old queued and running worker job using the old service.
Check the workflow's Actions page, including pending Discussion-concurrency
runs. Do not merely wait for three containers to look idle. Old jobs retain
generic labels and could otherwise steal a newly labeled runner; new labeled
jobs cannot be picked up by the old generic pool.

After the old queue drains, stop the old service. Deploy the reviewed worker
workflow and matching launcher checkout during the same window. Use the stable
`main` checkout at `/home/nsl/Yuetai/RSI_server/RSI-Skills`, with the local auth
and provider files prepared above. After the reviewed changes are merged and
pushed and the old jobs have drained, install as `nsl`:

```bash
systemctl --user stop rsi-task-worker.service
cd /home/nsl/Yuetai/RSI_server/RSI-Skills
git pull --ff-only
install -d -m 0770 /home/nsl/Yuetai/RSI_server/runner-runs
install -d -m 0700 /home/nsl/.config/systemd/user
install -m 0600 runner/rsi-task-worker.service \
  /home/nsl/.config/systemd/user/rsi-task-worker.service
systemctl --user daemon-reload
systemctl --user enable rsi-task-worker.service
systemctl --user restart rsi-task-worker.service
systemctl --user status rsi-task-worker.service --no-pager
journalctl --user -u rsi-task-worker.service -n 100 --no-pager
```

Before enabling recovery, the `nsl` host `gh` login needs **Actions read/write**
on both `OpenRSI-Foundation/RSI-Skills` and `OpenRSI-Foundation/OpenRSI-Index`, plus its existing
runner-registration permission. The Dispatcher GitHub App also needs
**Actions read** on `RSI-Skills` to reconcile accepted dispatches; approve that
App installation permission update before deploying the matching workflows.
The existing App keys stay in GitHub secrets; no new secret or App key is
copied to W2. Existing slot 1–3 logins and slot 4–6 API files are unchanged;
do not rerun their credential bootstrap just to deploy recovery.

No GitHub token or API key belongs in this unit. An administrator can run
`loginctl enable-linger nsl` once for startup
before login. Only resume submissions after the service starts successfully.
Later, an explicitly authorized W2 smoke must verify actual API credentials,
provider compatibility, and all six phase calls; offline tests do not establish
network or service health. API usage may incur charges.

Drain before routine service restarts too: stopping the service removes active
containers, and reservations are local to the running supervisor. An unexpected
restart can interrupt jobs. Recovery only reruns recognized temporary GitHub
failures; it does not automatically rerun jobs cancelled by an operator restart.

## Primary-only fallback

Keep the new worker labels and queue-aware launcher. After draining and stopping
the pool, remove all three `--api-auth-file` arguments and `--provider-config`
from the installed unit's `ExecStart`; then run `daemon-reload`, `restart`,
`status`, and `journalctl` as above. Leave the exact six-name cleanup commands
in place. This limits new reservations to login slots 1–3 without changing
workflow routing. Returning to an old generic pool requires another coordinated
workflow rollback and full drain.

For a foreground primary-only run while the service is stopped:

```bash
python3 -m automation.runner.launch_pool \
  --repository OpenRSI-Foundation/RSI-Skills \
  --auth-file /home/nsl/.codex-rsi-task-worker/slot-1/auth.json \
  --auth-file /home/nsl/.codex-rsi-task-worker/slot-2/auth.json \
  --auth-file /home/nsl/.codex-rsi-task-worker/slot-3/auth.json \
  --archive-root /home/nsl/Yuetai/RSI_server/runner-runs
```
