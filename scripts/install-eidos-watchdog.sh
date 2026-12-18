#!/usr/bin/env bash
# Install the user service that relaunches EidosBot after it exits.
# Does not stop or restart an EidosBot that is already running.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
TEMPLATE="$ROOT/deploy/systemd/eidosbot-watchdog.service.in"
DEST="$UNIT_DIR/eidosbot-watchdog.service"

mkdir -p "$UNIT_DIR"
sed "s|@ROOT@|${ROOT}|g" "$TEMPLATE" >"$DEST"
chmod 644 "$DEST"
chmod 755 "$ROOT/scripts/eidos-watchdog.sh"

systemctl --user daemon-reload
systemctl --user enable --now eidosbot-watchdog.service
systemctl --user --no-pager --full status eidosbot-watchdog.service
