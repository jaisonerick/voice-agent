---
name: modal
description: Operate Modal (modal.com) deployments — deploy apps, fetch/stream logs, manage secrets, inspect containers, roll back versions. Auto-invoke when user mentions "modal deploy", "modal logs", "modal app", "check modal", "modal container", "modal secret", "modal rollback", or asks about a deployed Modal app's status, URL, or history. Covers the CLI (`modal`) which is configured and authenticated on this machine.
allowed-tools:
  - Bash
  - Read
  - Write
  - Edit
  - Grep
  - Glob
---

# Modal Operations

The `modal` CLI is installed and authenticated on this machine. Auth lives in `~/.modal.toml` under the `jaisonerick` profile (workspace `jaisonerick`). Don't try to re-authenticate — if a command fails with an auth error, tell the user rather than running `modal setup`.

## The `modal` binary

`modal` is installed per-project inside each project's `.venv`. It is NOT on the global `PATH` via asdf shims — `which modal` from a project dir will fail with "No version is set for command modal" unless the venv is activated.

**Always prefix commands with venv activation:**

```bash
source .venv/bin/activate && modal <command>
```

If the project uses `uv`, `uv run modal <command>` also works.

Client version as of this skill: `1.4.1`.

## Deploying

```bash
source .venv/bin/activate && modal deploy <app_file>.py
```

For this repo the entrypoint is `modal_app.py`:

```bash
source .venv/bin/activate && modal deploy modal_app.py
```

Deploy prints the app ID, version, and public URL of any `@modal.asgi_app()` or `@modal.web_endpoint()` functions. Capture the URL from the last deploy output — it's the `wss://...modal.run` host that Twilio hits.

**Hot-reload for local iteration** (no need to redeploy on every edit):

```bash
source .venv/bin/activate && modal serve modal_app.py
```

`serve` gives a temporary URL that tears down when you Ctrl-C. Prefer `serve` for development, `deploy` for production.

## Listing apps

```bash
source .venv/bin/activate && modal app list
```

Shows app ID, description (= app name in `modal.App(...)`), state, task count, and creation timestamp. Most commands accept either the name (e.g. `voice-agent`) or the app ID (`ap-...`).

## Logs

**Fetch recent logs (exits immediately, last 100 lines):**

```bash
source .venv/bin/activate && modal app logs voice-agent
```

**Stream live logs (follow mode):**

```bash
source .venv/bin/activate && modal app logs -f voice-agent
```

**Useful filters:**

```bash
# Search for a substring
modal app logs voice-agent --search "DTXSilenceWatchdog"

# Filter by stream
modal app logs voice-agent -s stderr
modal app logs voice-agent -s stdout
modal app logs voice-agent -s system

# Prefix each line with a timestamp
modal app logs voice-agent --timestamps

# Filter by container/function/function-call ID
modal app logs voice-agent --container ta-xxxxx
modal app logs voice-agent --function fu-xxxxx
modal app logs voice-agent --function-call fc-xxxxx
```

**Redirecting to a file for analysis:**

```bash
source .venv/bin/activate && modal app logs voice-agent --timestamps > /tmp/voice-agent/modal-logs-$(date +%s).log
```

NEVER write log dumps inside the project dir — use `/tmp/<project-name>/` per the global conventions.

## Containers

**List running containers:**

```bash
source .venv/bin/activate && modal container list
```

**Logs for a specific container:**

```bash
source .venv/bin/activate && modal container logs ta-xxxxx
```

**Exec into a container (debug running task):**

```bash
source .venv/bin/activate && modal container exec ta-xxxxx -- bash
# or a one-shot:
modal container exec ta-xxxxx -- ls /tmp/voice-agent/calls/
```

This is how you pull files written to the container's `/tmp` (e.g. `AudioCapture` WAV files) for offline analysis. The container is ephemeral — pull files before `scaledown_window` expires or the container is stopped.

**Stop a running container:**

```bash
source .venv/bin/activate && modal container stop ta-xxxxx
```

## Secrets

Secrets are managed in the Modal dashboard or via CLI and mounted into functions via `modal.Secret.from_name("<name>")`. For voice-agent, the secret is `voice-agent-secrets`.

```bash
# List
source .venv/bin/activate && modal secret list

# Create (interactive; prompts for key/value pairs)
source .venv/bin/activate && modal secret create <name> KEY1=value1 KEY2=value2

# Delete
source .venv/bin/activate && modal secret delete <name>
```

**Rotating a key:** delete + recreate. Modal does not support in-place secret updates via CLI as of 1.4.1. Any running containers using `min_containers>=1` will still hold the old values until they scale down or you redeploy.

## Deployment history and rollback

```bash
# Show version history with commit SHA and deployer
source .venv/bin/activate && modal app history voice-agent

# Roll back to a previous version
source .venv/bin/activate && modal app rollback voice-agent v7
```

The history view flags versions from an uncommitted-changes working tree with `*` on the commit SHA — useful signal when debugging "why is prod different from git HEAD?".

## Stopping an app

```bash
source .venv/bin/activate && modal app stop voice-agent
```

Stops all containers for the app. Deployment config remains; next invocation/trigger (or `modal deploy`) starts a fresh container.

## Health checks

There's no dedicated health subcommand. For an `@modal.asgi_app()`, health-check the HTTP endpoint directly. The voice-agent exposes `GET /`:

```bash
# Grab the URL from `modal app list` / deploy output / dashboard, then:
curl -s https://<app-hash>.modal.run/
# → {"status":"running"}
```

For non-HTTP apps, `modal container list` + `modal app logs` is the closest thing to a health check.

## Dashboards

```bash
# Workspace dashboard
source .venv/bin/activate && modal dashboard

# Specific app dashboard
source .venv/bin/activate && modal app dashboard voice-agent
```

Opens the browser. The dashboard has the richest view — container timeline, per-container logs, image build history, billing. When CLI output is ambiguous, send the user to the dashboard.

## Common patterns

### "The last call hung — pull the logs"

```bash
source .venv/bin/activate && modal app logs voice-agent --timestamps > /tmp/voice-agent/last-call.log
# Then read the file locally with the Read tool
```

If the user just finished a call, wait a few seconds before pulling — Modal's log buffer sometimes lags real-time by 1–3s.

### "Redeploy after a fix"

```bash
source .venv/bin/activate && modal deploy modal_app.py
# Confirm new version in history
modal app history voice-agent | head -3
```

Any user making a test call after you redeploy will hit the new version within seconds (Modal routes new requests to the newest deployment; existing containers drain).

### "Pull a file from the container"

```bash
# Find the container
modal container list
# Exec to copy to stdout, redirect locally
modal container exec ta-xxxxx -- cat /tmp/voice-agent/calls/<call_id>/caller-audio.wav \
  > /tmp/voice-agent/caller-audio.wav
```

Binary files survive fine through stdout capture.

## Constraints and gotchas

- **No `--no-verify` / shortcut flags.** Deploy fails → fix the code, don't try to bypass.
- **`min_containers=1` keeps a warm container** and also keeps it using old secrets until redeploy. Factor this in when rotating keys.
- **Log buffer lag.** Up to a few seconds between an event on the container and it appearing in `modal app logs`. For real-time, use `-f` streaming.
- **Scaledown window.** After `scaledown_window` seconds of no requests (voice-agent: 300s), the warm container is torn down. Files written to its `/tmp` are gone. Pull anything you need before then or write to a `modal.Volume`.
- **The CLI is per-venv, not global.** Always `source .venv/bin/activate` first.
- **Don't commit `~/.modal.toml`** — it contains the workspace's token secret. It's already in the user's home, not project-scoped.

## Known Modal apps (jaisonerick workspace)

| App | Entrypoint | Notes |
|---|---|---|
| `voice-agent` | `~/code/jaisonerick/voice-agent/modal_app.py` | Twilio ↔ Pipecat voice bot. `min_containers=1`, 3600s timeout, 300s scaledown. Secret: `voice-agent-secrets`. |

Update this table when operating on a new Modal app for the first time.
