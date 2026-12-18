#!/usr/bin/env bash
# Root login watchdog: recover from a stuck greeter after (crash) boots.
#
# Why: autologin normally logs tuf in ~1s after LightDM starts, but
# intermittently the machine lands on the login screen (or LightDM never
# starts and the box sits at a TTY) — fatal for unattended recovery,
# because the EidosBot watchdog is a *user* service that only starts
# once a session exists. This root service closes that gap: if the
# graphical target is up, uptime is past the boot grace period, and no
# session for the target user exists on seat0, restart LightDM once
# (re-triggers autologin) or start it if it is down. Attempts are
# capped per boot so a genuinely broken greeter cannot loop forever.
#
# Install: sudo scripts/install-eidos-login-watchdog.sh
set -u

TARGET_USER="${EIDOS_LOGIN_USER:-tuf}"
GRACE_SEC="${EIDOS_LOGIN_GRACE_SEC:-180}"
MAX_ATTEMPTS="${EIDOS_LOGIN_MAX_ATTEMPTS:-5}"
STATE_DIR="/run/eidos-login-watchdog"
ATTEMPTS_FILE="$STATE_DIR/attempts"
LOG_TAG="eidos-login-watchdog"

mkdir -p "$STATE_DIR"
attempts=0
[[ -f "$ATTEMPTS_FILE" ]] && attempts=$(cat "$ATTEMPTS_FILE" 2>/dev/null || echo 0)
case "$attempts" in (*[!0-9]*|"") attempts=0 ;; esac

user_has_session() {
  loginctl list-sessions --no-legend 2>/dev/null \
    | awk -v u="$TARGET_USER" '$3 == u && $4 == "seat0" { found=1 } END { exit !found }'
}

while true; do
  sleep 60
  # Only act once boot has settled and the graphical target is wanted.
  uptime_sec=$(awk '{print int($1)}' /proc/uptime 2>/dev/null || echo 0)
  if (( uptime_sec < GRACE_SEC )); then
    continue
  fi
  if ! systemctl is-enabled --quiet display-manager.service 2>/dev/null \
     && ! systemctl is-active --quiet display-manager.service 2>/dev/null; then
    continue
  fi
  if user_has_session; then
    continue
  fi
  if (( attempts >= MAX_ATTEMPTS )); then
    logger -t "$LOG_TAG" "giving up after ${attempts} attempts: no ${TARGET_USER} session on seat0"
    exit 0
  fi
  attempts=$((attempts + 1))
  echo "$attempts" >"$ATTEMPTS_FILE"
  if systemctl is-active --quiet display-manager.service 2>/dev/null; then
    logger -t "$LOG_TAG" "no ${TARGET_USER} session ${uptime_sec}s after boot; restarting display manager (attempt ${attempts}/${MAX_ATTEMPTS})"
    systemctl restart display-manager.service || true
  else
    logger -t "$LOG_TAG" "display manager down and no ${TARGET_USER} session; starting it (attempt ${attempts}/${MAX_ATTEMPTS})"
    systemctl start display-manager.service || true
  fi
  # Grace for the autologin session to appear before the next check.
  sleep 60
done
