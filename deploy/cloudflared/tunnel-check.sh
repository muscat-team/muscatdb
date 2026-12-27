#!/usr/bin/env bash
# Health check for the Cloudflare Access tunnel (issue #50), run from cron:
#
#   */5 * * * * bash $MUSCATDB_ROOT/deploy/cloudflared/tunnel-check.sh >> $MUSCATDB_ROOT/logs/tunnel-check.log 2>&1
#
# The tunnel is the only way external collaborators reach the app, and nothing
# on ut2 fails when it drops, so this is the only signal. Two checks:
#
#   1. cloudflared's local readiness endpoint answers 200 (it answers 503 while
#      the tunnel has no connection to Cloudflare's edge).
#   2. With TUNNEL_PUBLIC_URL set, the public hostname redirects to the team's
#      *.cloudflareaccess.com login. Report a failed request separately from an unexpected
#      HTTP response so operators can diagnose intermittent connectivity.
#
# A failed public request (no HTTP response at all) alerts only once it has
# failed on PUBLIC_FAILURE_ALERT_AFTER consecutive runs. From ut2 the hostname
# fails to resolve, or port 443 refuses, for 5-10 minutes several times a day
# while cloudflared stays ready, so a single failure says more about ut2's own
# network than about collaborators being locked out (#509). Every other problem
# alerts on its first run.
#
# Alerts Slack (deploy/notify-slack.sh) only when the state changes -- a new
# problem, a different problem, or recovery -- never on every run. The state
# advances only once the alert was delivered, so a lost alert is sent again on
# the next run. Exits 1 while a problem persists so the cron log shows it, and
# 2 when an alert could not be delivered.
#
# Plain bash 3.2 (no ${var,,}), so it behaves the same on a macOS checkout.
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
METRICS_URL="${TUNNEL_METRICS_URL:-http://127.0.0.1:20241/ready}"
PUBLIC_URL="${TUNNEL_PUBLIC_URL:-}"
STATE_FILE="${TUNNEL_CHECK_STATE:-$ROOT/logs/tunnel-check.state}"
STREAK_FILE="${STATE_FILE}.public-failures"
PUBLIC_FAILURE_ALERT_AFTER=3
mkdir -p "$(dirname "$STATE_FILE")"
previous="$(cat "$STATE_FILE" 2>/dev/null || echo ok)"

alert() {
  NOTIFY_SLACK_STRICT=1 bash "$ROOT/deploy/notify-slack.sh" "$1"
}

# Stable keys decide whether the state changed; the details only go in the
# message, so repeated failures of the same kind do not re-alert.
keys=()
details=()
request_failed=""

code="$(curl -s -o /dev/null -w '%{http_code}' -m 5 "$METRICS_URL")"
if [ "$code" != "200" ]; then
  keys+=("tunnel-not-ready")
  details+=("tunnel not ready: ${METRICS_URL} answered ${code} (000: cloudflared not listening)")
fi

if [ -n "$PUBLIC_URL" ]; then
  curl_status=0
  probe="$(curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n%header{location}\n%{errormsg}' -m 10 "$PUBLIC_URL")" || curl_status=$?
  read -r pcode location <<< "$probe"
  if [ "$curl_status" -eq 0 ]; then
    host="${location#*://}"
    host="${host%%/*}"
    host="${host%%:*}"
    host="$(printf '%s' "$host" | tr '[:upper:]' '[:lower:]')"
    case "$pcode" in
      301|302|303|307) ;;
      *) host="" ;;
    esac
    case "$host" in
      *.cloudflareaccess.com) ;;
      *)
        keys+=("public-unexpected-response")
        details+=("expected Cloudflare Access login redirect from ${PUBLIC_URL}, got HTTP ${pcode}${location:+ -> ${location}}")
        ;;
    esac
  else
    transfer_details="${probe#*$'\n'}"
    # curl can leave redirect_url empty when the body transfer fails.
    location="${location:-${transfer_details%%$'\n'*}}"
    curl_error="curl ${curl_status}: ${transfer_details#*$'\n'}"
    if [[ "$pcode" =~ ^[1-5][0-9][0-9]$ ]]; then
      keys+=("public-incomplete-response")
      details+=("incomplete response from ${PUBLIC_URL}, got HTTP ${pcode}${location:+ -> ${location}} (${curl_error})")
    else
      request_failed="public request failed for ${PUBLIC_URL} (${curl_error})"
    fi
  fi
fi

streak=0
pending=""
if [ -n "$request_failed" ]; then
  streak="$(cat "$STREAK_FILE" 2>/dev/null || echo 0)"
  [[ "$streak" =~ ^[0-9]+$ ]] || streak=0
  streak=$((streak + 1))
  case ",${previous}," in
    *,public-request-failed,*) already_alerted=1 ;;
    *) already_alerted=0 ;;
  esac
  if [ "$streak" -ge "$PUBLIC_FAILURE_ALERT_AFTER" ] || [ "$already_alerted" -eq 1 ]; then
    keys+=("public-request-failed")
    details+=("$request_failed")
  else
    pending="public request failed (${streak}/${PUBLIC_FAILURE_ALERT_AFTER} before alerting): ${request_failed}"
  fi
fi
printf '%s\n' "$streak" > "$STREAK_FILE"

current="ok"
if [ "${#keys[@]}" -gt 0 ]; then
  current="$(IFS=,; echo "${keys[*]}")"
fi
message="$(IFS=';'; echo "${details[*]:-}")"

echo "$(date -u '+%Y-%m-%d %H:%M:%S UTC') ${current}${message:+: ${message}}${pending:+; ${pending}}"

# A public failure still below the threshold is not a recovery: keep the
# previous state, so "recovered" is sent only once the public path works too.
if [ "$current" = "ok" ] && [ -n "$pending" ]; then
  current="$previous"
fi

if [ "$current" != "$previous" ]; then
  if [ "$current" = "ok" ]; then
    text=":white_check_mark: muscat-db tunnel on $(hostname) recovered (was: ${previous})"
  else
    text=":rotating_light: muscat-db tunnel on $(hostname): ${message}. External collaborators may be locked out. See notes/DEPLOYMENT.md, Cloudflare Access tunnel."
  fi
  if ! alert "$text"; then
    echo "alert not delivered; the state stays '${previous}' so the next run sends it again"
    exit 2
  fi
  printf '%s\n' "$current" > "$STATE_FILE"
fi

[ "$current" = "ok" ] && [ -z "$pending" ]
