#!/bin/bash
# Pull-based auto-deploy for the LINE connector on chococlaw.
#
# Runs as root from line-connector-autodeploy.timer every 5 minutes:
#   1. ask GitHub for the current master commit (no credentials, public repo)
#   2. if it differs from the deployed one, install exactly that commit into
#      the connector's venv (as the service user), restart the service
#   3. health check: service active and the local API answers (401 is fine)
#   4. on failure, reinstall the previous commit, restart, and alert
#
# Nothing on GitHub can log in here; the VPS only reads the repo.
# Optional Slack alerts: put SLACK_WEBHOOK_URL=... in /etc/line-connector-autodeploy.env (root, 600).
set -u
umask 077

REPO_URL="https://github.com/liyoungc/hermes-plugin-line"
SERVICE="line-connector"
APP_USER="chococlaw"
APP_DIR="/home/chococlaw/line-connector"
API_URL="http://127.0.0.1:18792/api/v1/groups"
STATE_DIR="/var/lib/line-connector-autodeploy"
ENV_FILE="/etc/line-connector-autodeploy.env"

mkdir -p "$STATE_DIR"
DEPLOYED_FILE="$STATE_DIR/deployed-sha"
FAILED_FILE="$STATE_DIR/failed-sha"

log() { echo "autodeploy: $*"; }
notify() {
  local url=""
  [ -r "$ENV_FILE" ] && url="$(sed -n 's/^SLACK_WEBHOOK_URL=//p' "$ENV_FILE" | head -1 | tr -d "\"'")"
  [ -n "$url" ] || return 0
  python3 -c 'import json,sys; print(json.dumps({"text": sys.argv[1]}))' "$1" \
    | curl -fsS -m 10 -H 'Content-Type: application/json' --data @- "$url" >/dev/null || log "slack notify failed"
}

install_sha() {
  runuser -u "$APP_USER" -- "$APP_DIR/venv/bin/pip" install --quiet --upgrade --force-reinstall --no-deps \
    "git+$REPO_URL@$1"
}

healthy() {
  local code
  sleep 8
  systemctl is-active --quiet "$SERVICE" || return 1
  code="$(curl -s -o /dev/null -m 5 -w '%{http_code}' "$API_URL")"
  [ "$code" = 401 ] || [ "$code" = 200 ]
}

latest="$(git ls-remote "$REPO_URL" refs/heads/master 2>/dev/null | cut -f1)"
if ! printf '%s' "$latest" | grep -Eq '^[0-9a-f]{40}$'; then
  log "could not read master from GitHub; skipping"
  exit 0
fi
deployed="$(cat "$DEPLOYED_FILE" 2>/dev/null || true)"
[ "$latest" = "$deployed" ] && exit 0
if [ "$latest" = "$(cat "$FAILED_FILE" 2>/dev/null || true)" ]; then
  exit 0  # already rolled back from this commit; wait for a newer one
fi

short="${latest:0:7}"
log "deploying $short (was ${deployed:0:7})"
if install_sha "$latest" && systemctl restart "$SERVICE" && healthy; then
  echo "$latest" > "$DEPLOYED_FILE"
  rm -f "$FAILED_FILE"
  log "deployed $short"
  notify "巧可 LINE 連接器已自動更新到 $short ✅"
  exit 0
fi

log "deploy of $short failed; rolling back"
echo "$latest" > "$FAILED_FILE"
if [ -n "$deployed" ] && install_sha "$deployed" && systemctl restart "$SERVICE" && healthy; then
  notify "⚠️ 巧可 LINE 連接器自動更新到 $short 失敗，已退回 ${deployed:0:7}。請看 journalctl -u $SERVICE。"
else
  notify "🚨 巧可 LINE 連接器自動更新到 $short 失敗，而且退回也失敗。巧可可能沒有在回群組，請盡快處理（journalctl -u $SERVICE）。"
fi
exit 1
