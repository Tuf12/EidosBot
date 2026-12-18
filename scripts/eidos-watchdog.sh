#!/usr/bin/env bash
# Keep one EidosBot desktop app running in this graphical session.
# If a copy is already up, this only watches it. If it exits, this starts it again.
# Pause relaunch without stopping the current app:
#   touch "${XDG_STATE_HOME:-$HOME/.local/state}/eidosbot/watchdog.pause"
# Resume:
#   rm -f "${XDG_STATE_HOME:-$HOME/.local/state}/eidosbot/watchdog.pause"
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1

PYTHON="$ROOT/venv/bin/python3"
STATE="${XDG_STATE_HOME:-$HOME/.local/state}/eidosbot"
LOG="$STATE/watchdog.log"
APP_LOG="$STATE/launch.log"
PAUSE="$STATE/watchdog.pause"
LOCK="$STATE/watchdog.lock"
CRASH_FILE="$STATE/crash-times.txt"
mkdir -p "$STATE"

# Crash-loop guard: pause after MAX_CRASHES non-zero exits within CRASH_WINDOW_SEC.
MAX_CRASHES="${EIDOS_WATCHDOG_MAX_CRASHES:-5}"
CRASH_WINDOW_SEC="${EIDOS_WATCHDOG_CRASH_WINDOW_SEC:-600}"
# Timing knobs (env-overridable so the guard is testable without real waits).
SETTLE_SEC="${EIDOS_WATCHDOG_LAUNCH_SETTLE_SEC:-8}"
EXIT_SETTLE_SEC="${EIDOS_WATCHDOG_EXIT_SETTLE_SEC:-5}"
BACKOFF_BASE_SEC="${EIDOS_WATCHDOG_BACKOFF_BASE_SEC:-8}"
# GPU preflight thresholds (mirror eidos.models.gpu_governor defaults).
GPU_MAX_VRAM_PCT="${EIDOS_WATCHDOG_GPU_MAX_VRAM_PCT:-85}"
GPU_MIN_FREE_MB="${EIDOS_WATCHDOG_GPU_MIN_FREE_MB:-2048}"
GPU_MAX_TEMP_C="${EIDOS_WATCHDOG_GPU_MAX_TEMP_C:-80}"
GPU_MAX_POWER_PCT="${EIDOS_WATCHDOG_GPU_MAX_POWER_PCT:-90}"
GPU_MAX_UTIL_PCT="${EIDOS_WATCHDOG_GPU_MAX_UTIL_PCT:-85}"

log() {
  if [[ -f "$LOG" ]]; then
    local bytes
    bytes=$(stat -c%s "$LOG" 2>/dev/null || echo 0)
    if (( bytes > 1048576 )); then
      mv -f "$LOG" "$LOG.1"
    fi
  fi
  echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >>"$LOG"
}

prune_crashes() {
  [[ -f "$CRASH_FILE" ]] || return 0
  local now cutoff tmp
  now=$(date +%s)
  cutoff=$((now - CRASH_WINDOW_SEC))
  tmp="$CRASH_FILE.tmp.$$"
  awk -v cutoff="$cutoff" '$1+0 > cutoff' "$CRASH_FILE" >"$tmp" 2>/dev/null || true
  mv -f "$tmp" "$CRASH_FILE"
}

crash_count() {
  prune_crashes
  if [[ -f "$CRASH_FILE" ]]; then
    wc -l <"$CRASH_FILE" | tr -d ' '
  else
    echo 0
  fi
}

# Record one exited launch. Every non-zero exit counts, whatever the runtime:
# an instance that survives minutes then OOMs on GPU work is still crashing.
record_exit() {
  local rc="$1" runtime="$2" count
  if (( rc == 0 )); then
    log "pid exited cleanly after ${runtime}s (exit 0)"
    return 0
  fi
  prune_crashes
  date +%s >>"$CRASH_FILE"
  count=$(crash_count)
  log "pid exited with code ${rc} after ${runtime}s (crashes in window: ${count}/${MAX_CRASHES})"
  if (( count >= MAX_CRASHES )); then
    touch "$PAUSE"
    log "CRASH LOOP: ${count} crashes within ${CRASH_WINDOW_SEC}s; pausing relaunch until ${PAUSE} is removed"
  fi
}

# Prints a breach reason and returns 0 when the GPU is not fit to relaunch
# into; prints nothing and returns 1 otherwise (including no nvidia-smi).
gpu_breach_reason() {
  command -v nvidia-smi >/dev/null 2>&1 || return 1
  local row used total temp power util limit
  row=$(nvidia-smi --query-gpu=memory.used,memory.total,temperature.gpu,power.draw,utilization.gpu,power.limit --format=csv,noheader,nounits 2>/dev/null | head -n 1 | tr -d ' ') || return 1
  [[ -n "$row" ]] || return 1
  IFS=',' read -r used total temp power util limit <<<"$row"
  local reason
  reason=$(awk -v used="$used" -v total="$total" -v temp="$temp" -v power="$power" \
    -v util="$util" -v limit="$limit" \
    -v maxpct="$GPU_MAX_VRAM_PCT" -v minfree="$GPU_MIN_FREE_MB" \
    -v maxtemp="$GPU_MAX_TEMP_C" -v maxpower="$GPU_MAX_POWER_PCT" \
    -v maxutil="$GPU_MAX_UTIL_PCT" '
    BEGIN {
      if (total+0 <= 0) exit 0
      free = total - used
      if (used/total*100 >= maxpct) printf "VRAM %d/%dMB >= %s%%", used, total, maxpct
      else if (free < minfree) printf "free VRAM %dMB < %sMB", free, minfree
      else if (temp+0 >= maxtemp) printf "temperature %dC >= %sC", temp, maxtemp
      else if (limit+0 > 0 && power/limit*100 >= maxpower) printf "power %dW >= %s%% of %dW limit", power, maxpower, limit
      else if (util+0 >= maxutil) printf "utilization %s%% >= %s%%", util, maxutil
    }')
  [[ -n "$reason" ]] || return 1
  printf '%s\n' "$reason"
  return 0
}

exec 9>"$LOCK"
if ! flock -n 9; then
  log "another watchdog is already running; exiting"
  exit 0
fi

GATEWAY_PORT=8420
if [[ -f "$ROOT/config.yaml" ]]; then
  parsed=$(awk '
    $0 ~ /^gateway:/ { in_gw=1; next }
    in_gw && $0 ~ /^[^ #[:space:]]/ { in_gw=0 }
    in_gw && $0 ~ /^[[:space:]]+port:/ { print $2; exit }
  ' "$ROOT/config.yaml")
  if [[ "$parsed" =~ ^[0-9]+$ ]]; then
    GATEWAY_PORT=$parsed
  fi
fi

export DISPLAY="${DISPLAY:-:0}"
export XAUTHORITY="${XAUTHORITY:-$HOME/.Xauthority}"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=${XDG_RUNTIME_DIR}/bus}"
export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-xcb}"
export PYTHONUNBUFFERED=1

display_num="${DISPLAY#:}"
display_num="${display_num%%.*}"
XSOCK="/tmp/.X11-unix/X${display_num}"

# Background jobs get their own process group. disown keeps a relaunch
# alive if this watcher is restarted.
set -m

desktop_pids() {
  local pid cmd pids
  pids=$(pgrep -f -- '-m eidos.main' || true)
  for pid in $pids; do
    cmd=$(ps -p "$pid" -o args= 2>/dev/null || true)
    [[ -z "$cmd" ]] && continue
    case "$cmd" in
      *eidos-watchdog*|*pgrep*) continue ;;
      *--job-init*|*--job-run*|*--job-status*|*--job-summary*) continue ;;
    esac
    case "$cmd" in
      *python*) printf '%s\n' "$pid" ;;
    esac
  done
}

port_listening() {
  ss -ltnH "sport = :${GATEWAY_PORT}" 2>/dev/null | grep -q .
}

display_ready() {
  [[ -S "$XSOCK" && -r "$XAUTHORITY" ]]
}

log "watchdog started (display ${DISPLAY}, gateway port ${GATEWAY_PORT})"

logged_existing=0
running=()

trap 'log "watchdog stopping"; exit 0' TERM INT

while true; do
  if [[ -f "$PAUSE" ]]; then
    if (( logged_existing != 2 )); then
      log "paused; relaunch is off until ${PAUSE} is removed"
      logged_existing=2
    fi
    sleep 5
    continue
  fi

  mapfile -t running < <(desktop_pids)
  if ((${#running[@]} > 0)); then
    if (( logged_existing != 1 )); then
      log "EidosBot already running (pid ${running[*]}); watching"
      logged_existing=1
    fi
    sleep 3
    continue
  fi
  logged_existing=0

  if port_listening; then
    log "gateway port ${GATEWAY_PORT} is still in use; waiting"
    sleep 5
    continue
  fi

  if ! display_ready; then
    log "desktop display ${DISPLAY} is not available; will retry"
    sleep 15
    continue
  fi

  if [[ ! -x "$PYTHON" ]]; then
    log "python not executable at ${PYTHON}"
    sleep 30
    continue
  fi

  mapfile -t running < <(desktop_pids)
  if ((${#running[@]} > 0)); then
    continue
  fi

  crash_n=$(crash_count)
  if (( crash_n > 0 )); then
    delay=$(( crash_n > 4 ? 120 : BACKOFF_BASE_SEC * (2 ** (crash_n - 1)) ))
    if (( delay > 120 )); then
      delay=120
    fi
    log "recent crashes=${crash_n}; waiting ${delay}s before relaunch"
    sleep "$delay"
    if [[ -f "$PAUSE" ]]; then
      continue
    fi
    mapfile -t running < <(desktop_pids)
    if ((${#running[@]} > 0)) || port_listening; then
      continue
    fi
  fi

  if breach=$(gpu_breach_reason); then
    log "GPU not fit to relaunch into (${breach}); waiting"
    sleep 15
    continue
  fi

  log "EidosBot is down; launching"
  echo "$(date '+%Y-%m-%d %H:%M:%S') watchdog launching" >>"$APP_LOG"
  "$PYTHON" -m eidos.main --gui >>"$APP_LOG" 2>&1 < /dev/null &
  child=$!
  echo "$child" >"$STATE/eidos.pid"

  start_ts=$(date +%s)
  sleep "$SETTLE_SEC"
  if ! kill -0 "$child" 2>/dev/null; then
    wait "$child"
    rc=$?
    record_exit "$rc" $(( $(date +%s) - start_ts ))
    if [[ -f "$PAUSE" ]]; then
      log "crash-loop pause engaged; not relaunching"
    fi
    sleep "$EXIT_SETTLE_SEC"
    continue
  fi

  log "launched pid ${child}"
  wait "$child"
  rc=$?
  runtime=$(( $(date +%s) - start_ts ))
  record_exit "$rc" "$runtime"
  sleep "$EXIT_SETTLE_SEC"
done
