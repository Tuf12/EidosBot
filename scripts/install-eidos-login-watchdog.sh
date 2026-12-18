#!/usr/bin/env bash
# Install the root login watchdog (needs sudo). Run once:
#   sudo bash scripts/install-eidos-login-watchdog.sh
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo: sudo bash scripts/install-eidos-login-watchdog.sh" >&2
  exit 1
fi

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LIB_DIR="/usr/local/lib/eidosbot"
UNIT="/etc/systemd/system/eidos-login-watchdog.service"

mkdir -p "$LIB_DIR"
install -m 0755 "$ROOT/scripts/eidos-login-watchdog.sh" "$LIB_DIR/eidos-login-watchdog.sh"
install -m 0644 "$ROOT/deploy/systemd/eidos-login-watchdog.service.in" "$UNIT"

systemctl daemon-reload
systemctl enable --now eidos-login-watchdog.service
systemctl --no-pager --full status eidos-login-watchdog.service | head -20
echo "Installed. Log: journalctl -u eidos-login-watchdog -f"
