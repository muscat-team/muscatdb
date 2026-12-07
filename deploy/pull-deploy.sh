#!/usr/bin/env bash
# Pull-based deploy for one checkout, run from cron (see issue #131).
#
# deploy.yml's push-triggered SSH deploy could never reach this host: it runs
# on GitHub-hosted runners, and this host is not reachable by SSH from
# outside without the VPN. Instead, this script polls this checkout's remote
# branch and, on a new SHA, resets to it and relaunches the app -- outbound
# only, no inbound path, no runner, no deploy key held by GitHub.
#
# Usage:  deploy/pull-deploy.sh <branch> <tmux-session> <port>
#
# Intended to run as the deployed copy inside each checkout (e.g.
# $HOME/deploy/main/app/deploy/pull-deploy.sh), from cron, so the checkout it
# deploys and the script that deploys it are the same tracked, reviewable
# file -- not a separate copy living only on the host. See
# notes/deploy-staging-plan.md Gate F for the cron entries.

set -euo pipefail

usage() {
  echo "usage: $0 <branch> <tmux-session> <port>" >&2
  exit 2
}
[ $# -ge 3 ] || usage

BRANCH="$1"
TMUX_SESSION="$2"
PORT="$3"

UV="${UV_BIN:-/ut2/jerome/.local/bin/uv}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_PATH="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$DEPLOY_PATH"

# Same convention as /etc/muscat-db/proxy-secret (deploy/setup-nginx.sh):
# root-owned directory, secret file readable only by the deploy account. Not
# committed, not printed -- create it by hand before relying on failure
# alerts: `install -o "$(whoami)" -g root -m 600 /dev/stdin
# /etc/muscat-db/slack-webhook-url <<< 'https://hooks.slack.com/...'`
SLACK_WEBHOOK_FILE="${SLACK_WEBHOOK_FILE:-/etc/muscat-db/slack-webhook-url}"

send_slack() {
  local text="$1"
  if [ -r "$SLACK_WEBHOOK_FILE" ]; then
    local webhook
    webhook="$(cat "$SLACK_WEBHOOK_FILE")"
    if [ -n "$webhook" ]; then
      curl -fsS -m 10 -X POST -H 'Content-type: application/json' \
        --data "{\"text\":\"${text}\"}" "$webhook" >/dev/null 2>&1 || true
    fi
  fi
}

notify_slack_failure() {
  # Accepts an explicit exit code (used when we fail a check ourselves, e.g.
  # the health check below) so callers aren't relying on `set -e`/ERR-trap
  # semantics, which do NOT fire for a bare `exit N` -- only for a command
  # that actually returns non-zero. Falls back to `$?` for the ERR-trap case.
  local exit_code="${1:-$?}"
  send_slack ":rotating_light: pull-deploy failed -- branch ${BRANCH}, $(hostname), exit ${exit_code}. Check ${DEPLOY_PATH}/logs/pull-deploy.log."
  # A dead cron job is the failure mode this whole script exists to avoid --
  # a missing/unreadable webhook file must not itself go silent, so it still
  # prints here even though it can't reach Slack.
  echo "$(date -u '+%Y-%m-%d %H:%M:%S UTC') FAILED (exit ${exit_code}), branch ${BRANCH}" >&2
  exit "$exit_code"
}
trap notify_slack_failure ERR

# The gate below compares the remote against the last *verified* deploy, not
# against HEAD: `git reset --hard` makes HEAD match the remote before uv sync
# or the relaunch even run, so gating on HEAD means a failure partway through
# (uv sync, or the health check below) is recorded as done -- the next poll
# sees HEAD == remote and no-ops forever, silently, with no further alert.
# This file only ever moves forward past a successful health check, so a
# stuck deploy keeps being retried (and keeps alerting) on every poll until it
# actually succeeds or a human intervenes.
STATE_DIR="$DEPLOY_PATH/logs"
mkdir -p "$STATE_DIR"
LAST_GOOD_SHA_FILE="${PULL_DEPLOY_MARKER_FILE:-$STATE_DIR/pull-deploy-last-good-sha}"

# Keep the lock through the post-reset exec. Only flock's parent process
# holds the descriptor, so a new tmux server cannot inherit it.
if [ "${PULL_DEPLOY_LOCKED:-0}" != 1 ]; then
  exec flock --nonblock --conflict-exit-code 0 --close "$STATE_DIR/pull-deploy.lock" \
    env PULL_DEPLOY_LOCKED=1 bash "$0" "$@"
fi

recovery_state="$STATE_DIR/pull-deploy-recovery-state"
report_recovery() {
  local state="$1" message="$2"
  if [ "$(cat "$recovery_state" 2>/dev/null || true)" != "$state" ]; then
    printf '%s\n' "$state" > "$recovery_state"
    echo "$BRANCH ($TMUX_SESSION, port $PORT): $message"
    send_slack "$BRANCH ($TMUX_SESSION, port $PORT) on $(hostname): $message"
  fi
}

# Only ECONNREFUSED means there is no listener. A slow HTTP handler, a
# connect timeout, or any other socket error cannot authorize a restart.
port_refused() {
  python3 - "$PORT" <<'PYTHON'
import errno
import socket
import sys

with socket.socket() as sock:
    sock.settimeout(2)
    sys.exit(0 if sock.connect_ex(("127.0.0.1", int(sys.argv[1]))) == errno.ECONNREFUSED else 1)
PYTHON
}

# `tmux send-keys`/`new-session` only confirm the pane accepted keystrokes,
# not that the process inside it is running -- verified against a real tmux
# session with a nonexistent command: exit 0, pane shows "command not found".
# Poll the app's own liveness probe instead of trusting tmux's exit status.
HEALTH_CHECK_TIMEOUT_S="${PULL_DEPLOY_HEALTH_TIMEOUT_S:-30}"
HEALTH_CHECK_INTERVAL_S="${PULL_DEPLOY_HEALTH_INTERVAL_S:-2}"

wait_for_healthy() {
  local deadline=$(($(date +%s) + HEALTH_CHECK_TIMEOUT_S))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    if curl -fsS -m 2 "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then
      return 0
    fi
    sleep "$HEALTH_CHECK_INTERVAL_S"
  done
  return 1
}

WEB_ENV_FILE="${PULL_DEPLOY_WEB_ENV_FILE:-$DEPLOY_PATH/.web-env}"
GIT_TIMEOUT_S="${PULL_DEPLOY_GIT_TIMEOUT_S:-120}"
UV_TIMEOUT_S="${PULL_DEPLOY_UV_TIMEOUT_S:-600}"

recovery_inputs_ready() (
  # An absent database mount must not turn into a newly created SQLite DB.
  if [ -f "$WEB_ENV_FILE" ]; then . "$WEB_ENV_FILE" || return 1; fi
  "$DEPLOY_PATH/.venv/bin/python" - <<'PYTHON'
import os
import sys
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(".env")
path = Path(os.environ.get("MUSCAT_DB_PATH", ""))
if not path.is_file() or not os.access(path, os.R_OK) or not path.stat().st_size:
    sys.exit(f"Recovery database is missing, unreadable or empty: {path}")
PYTHON
)

# A tmux server started here keeps this environment for every later pane, so
# the lock and re-exec guards must not reach it: a manual run from inside that
# server would otherwise skip the lock and the deploy gate.
tmux_clean() {
  env -u PULL_DEPLOY_LOCKED -u PULL_DEPLOY_REEXECED tmux "$@"
}

launch_cmd() {
  # The launch command carries its own cd, since it runs inside the pane, not
  # this script's shell.
  #
  # An optional per-checkout env file is sourced first when it exists, so the
  # relaunched app keeps settings a respawned pane would otherwise lose (the
  # output of `deploy/workers.py --profile prod web-env`, the Postgres control
  # plane variables). Absent file: no change in behaviour. Checked inside the
  # pane, at launch time, not when this script runs.
  # `serve --nginx` rather than bare uvicorn (#135): it runs _prepare_nginx_auth()
  # at launch, so a missing or unreadable proxy secret exits with one clear line
  # and fails the health check below, instead of starting healthy and 401-ing
  # every authenticated request. It binds 127.0.0.1 and honours the explicit
  # --port (#132); the database path still comes from MUSCAT_DB_PATH in the
  # checkout's .env.
  printf '%s' "cd '$DEPLOY_PATH' && { [ ! -f '$WEB_ENV_FILE' ] || . '$WEB_ENV_FILE'; } && $1 serve --nginx --port $PORT"
}

# The app always runs in the session's window named "web", and deploy and
# recovery both act on that window, never on whichever pane happens to be
# active. Recovery can start the app beside someone else's pane, and a deploy
# that then respawned the active pane would kill that pane, leave the old app
# on the port, and let it pass the health check for the new commit.
APP_WINDOW="web"

app_window_id() {
  { tmux_clean list-windows -t "=$TMUX_SESSION" -F '#{window_id} #{window_name}' 2>/dev/null || true; } |
    awk -v name="$APP_WINDOW" '{ id = $1; sub(/^[^ ]+ /, "") } $0 == name { print id; exit }'
}

# Deploy: replace the app with the new release.
relaunch() {
  local cmd window
  cmd="$(launch_cmd "$1")"
  window="$(app_window_id)"
  if [ -n "$window" ]; then
    tmux_clean respawn-pane -k -t "$window" "$cmd"
  elif tmux_clean has-session -t "=$TMUX_SESSION" 2>/dev/null; then
    # Without a "web" window there is no telling which window holds the app.
    # Replacing the current one would kill whatever someone left current, the
    # new app could not bind, and the old one would pass the health check.
    echo "tmux session $TMUX_SESSION has no window named $APP_WINDOW. Name the app's window with: tmux rename-window -t '$TMUX_SESSION:<index>' $APP_WINDOW" >&2
    return 1
  else
    tmux_clean new-session -d -s "$TMUX_SESSION" -n "$APP_WINDOW" -c "$DEPLOY_PATH" "$cmd"
  fi
}

# Recovery: nothing listens on the port. A "web" window still there holds the
# app's own dead or stuck pane, so restart it. Any other window is someone
# else's (a shell, a maintenance command): start the app in a new window
# beside it.
start_missing() {
  local cmd window
  cmd="$(launch_cmd "$1")"
  window="$(app_window_id)"
  if [ -n "$window" ]; then
    tmux_clean respawn-pane -k -t "$window" "$cmd"
  elif tmux_clean has-session -t "=$TMUX_SESSION" 2>/dev/null; then
    tmux_clean new-window -d -n "$APP_WINDOW" -t "=$TMUX_SESSION:" -c "$DEPLOY_PATH" "$cmd"
  else
    tmux_clean new-session -d -s "$TMUX_SESSION" -n "$APP_WINDOW" -c "$DEPLOY_PATH" "$cmd"
  fi
}

if [ "${PULL_DEPLOY_REEXECED:-0}" != "1" ]; then
  HEAD_SHA="$(git rev-parse HEAD)"
  LAST_GOOD_SHA="$(cat "$LAST_GOOD_SHA_FILE" 2>/dev/null || true)"
  if [ -n "$LAST_GOOD_SHA" ] && [ "$HEAD_SHA" = "$LAST_GOOD_SHA" ] && port_refused; then
    report_recovery down "Web listener absent. Attempting local recovery."
    if ! recovery_inputs_ready || ! start_missing "'$DEPLOY_PATH/.venv/bin/muscat-db'" || ! wait_for_healthy; then
      echo "Recovery failed for $BRANCH on port $PORT. Will retry on the next poll." >&2
      exit 1
    fi
    report_recovery up "Local web service recovered."
    exit 0
  fi

  if [ ! -f "$LAST_GOOD_SHA_FILE" ] && curl -fsS -m 2 "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then
    # Bootstrap a previously installed healthy checkout.
    printf '%s\n' "$HEAD_SHA" > "$LAST_GOOD_SHA_FILE"
    LAST_GOOD_SHA="$HEAD_SHA"
  fi
  if [ "$(cat "$recovery_state" 2>/dev/null || true)" = down ] && \
     curl -fsS -m 2 "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then
    report_recovery up "Local web service recovered."
  fi
  # A stalled network call would hold the lock, and every later poll,
  # including local recovery, would skip silently. Fail (and alert) instead.
  REMOTE_SHA="$(timeout "$GIT_TIMEOUT_S" git ls-remote origin "refs/heads/$BRANCH" | cut -f1)"
  [ -n "$REMOTE_SHA" ] || { echo "could not resolve origin/$BRANCH via ls-remote" >&2; notify_slack_failure 1; }

  if [ "$LAST_GOOD_SHA" = "$REMOTE_SHA" ] && [ "$HEAD_SHA" = "$REMOTE_SHA" ]; then
    exit 0
  fi

  echo "$(date -u '+%Y-%m-%d %H:%M:%S UTC') deploying $BRANCH: $LAST_GOOD_SHA -> $REMOTE_SHA"
  timeout "$GIT_TIMEOUT_S" git fetch origin "$BRANCH"
  git reset --hard "origin/$BRANCH"

  # git reset --hard just rewrote this script's own bytes on disk -- it is
  # deploy/pull-deploy.sh inside the checkout it deploys -- and bash reads a
  # running script's file incrementally as execution proceeds rather than
  # loading it whole up front. Continuing in this same process risks reading
  # torn or stale bytes for everything past this point. Re-exec a fresh
  # process instead, so the rest of the deploy runs from what is actually on
  # disk now.
  PULL_DEPLOY_REEXECED=1 exec "$0" "$@"
fi

# `--extra cluster` keeps psycopg installed: a bare `uv sync --dev` removes it
# from the venv on every deploy, and the worker fleet runs this checkout's
# interpreter (deploy/workers.py --profile prod), so it would crash on import.
# Bounded like the git calls: a hung sync would hold the lock, and every later
# poll, including local recovery, would skip silently.
timeout "$UV_TIMEOUT_S" "$UV" sync --dev --extra cluster

relaunch "'$UV' run muscat-db" || notify_slack_failure 1
if ! wait_for_healthy; then
  echo "$(date -u '+%Y-%m-%d %H:%M:%S UTC') health check failed for $BRANCH on 127.0.0.1:$PORT/healthz after relaunch" >&2
  notify_slack_failure 1
fi

# Only advance past a verified-healthy deploy -- see the note on
# LAST_GOOD_SHA_FILE above for why gating on this instead of HEAD matters.
git rev-parse HEAD > "$LAST_GOOD_SHA_FILE"
echo "$(date -u '+%Y-%m-%d %H:%M:%S UTC') deployed $BRANCH at $(git rev-parse HEAD)"
