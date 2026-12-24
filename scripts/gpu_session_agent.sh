#!/usr/bin/env bash
# Agent of `jobs serve`'s GPU sessions (GPU_SESSION_ENABLED=true) on the GPU
# machine, this PC. It must run whenever the PC is on: the service treats a
# PC whose agent has not checked in for GPU_HOST_SEEN_MINUTES as off, and
# then wakes it with Wake-on-LAN instead of asking first. A systemd user
# service started at login does that (the PC logs in on its own after an
# unattended boot), e.g. ~/.config/systemd/user/gpu-session-agent.service:
#
#   [Unit]
#   Description=GPU session agent for el-xurrer
#   [Service]
#   ExecStart=/path/to/el-xurrer/scripts/gpu_session_agent.sh
#   Restart=always
#   RestartSec=30
#   [Install]
#   WantedBy=default.target
#
# then `systemctl --user enable --now gpu-session-agent`.
#
# Every POLL_SECONDS it checks in with the service on the NAS (over ssh,
# inside its container) and reads the latest session:
#   - approved or running: starts ComfyUI from ../ComfyUI if it is not up;
#   - paused: stops the ComfyUI it started, so the GPU is free;
#   - done, after a session it served: stops the ComfyUI it started and, only
#     when the PC booted after the session's Wake-on-LAN packet (the pipeline
#     woke it), powers it off after POWEROFF_DELAY seconds. Stopping the
#     agent (Ctrl+C, `systemctl --user stop gpu-session-agent`) during that
#     countdown cancels it, and so does a new session that opened meanwhile.
#     A PC that was already on is never powered off.
#
# Replaces scripts/comfyui_for_nas.sh when sessions are on: that script
# decides on its own when the work is over.
#
# Usage: scripts/gpu_session_agent.sh [--no-poweroff]
# Env overrides: NAS_HOST, NAS_CONTAINER, COMFYUI_DIR, COMFY_PORT,
#                POLL_SECONDS, POWEROFF_DELAY, COMFYUI_READY_TIMEOUT,
#                CHECK_IN_TIMEOUT
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMFYUI_DIR="${COMFYUI_DIR:-$REPO_ROOT/../ComfyUI}"
COMFY_PORT="${COMFY_PORT:-8188}"
COMFY_URL="http://127.0.0.1:$COMFY_PORT"
COMFYUI_READY_TIMEOUT="${COMFYUI_READY_TIMEOUT:-180}"
NAS_HOST="${NAS_HOST:-nas}"
NAS_CONTAINER="${NAS_CONTAINER:-el-xurrer-jobs}"
POLL_SECONDS="${POLL_SECONDS:-60}"
POWEROFF_DELAY="${POWEROFF_DELAY:-120}"
# A check-in that hangs (a network path that drops mid-call, a stuck docker
# daemon) is cut here, so the loop goes on and the next poll retries.
CHECK_IN_TIMEOUT="${CHECK_IN_TIMEOUT:-60}"

POWEROFF=1
case "${1:-}" in
    --no-poweroff) POWEROFF=0 ;;
    "") ;;
    *) echo "Usage: $0 [--no-poweroff]" >&2; exit 2 ;;
esac

LOG_DIR="$REPO_ROOT/logs"
mkdir -p "$LOG_DIR"
COMFYUI_LOG="$LOG_DIR/comfyui.log"
STARTED_COMFYUI_PID=""
# Sessions this agent saw approved, running or paused: only their end can
# stop ComfyUI or power the PC off.
declare -A SERVED=()

log() { printf '%s %s\n' "$(date '+%F %T')" "$*"; }

comfy_up() {
    curl --silent --fail --max-time 5 --output /dev/null "$COMFY_URL/"
}

start_comfyui() {
    comfy_up && return 0
    if [[ -n "$STARTED_COMFYUI_PID" ]] && kill -0 "$STARTED_COMFYUI_PID" 2>/dev/null; then
        return 0  # still starting
    fi
    if [[ ! -d "$COMFYUI_DIR" ]]; then
        log "ComfyUI directory not found at $COMFYUI_DIR (set COMFYUI_DIR)." >&2
        return 1
    fi
    log "Starting ComfyUI in $COMFYUI_DIR (log: $COMFYUI_LOG)..."
    setsid env -C "$COMFYUI_DIR" uv run python main.py --listen 0.0.0.0 --port "$COMFY_PORT" \
        </dev/null >"$COMFYUI_LOG" 2>&1 &
    STARTED_COMFYUI_PID=$!
    local elapsed=0
    until comfy_up; do
        if ! kill -0 "$STARTED_COMFYUI_PID" 2>/dev/null; then
            log "ComfyUI exited during startup; see $COMFYUI_LOG." >&2
            STARTED_COMFYUI_PID=""
            return 1
        fi
        if (( elapsed >= COMFYUI_READY_TIMEOUT )); then
            log "ComfyUI not up after ${COMFYUI_READY_TIMEOUT}s; checking again next poll." >&2
            return 1
        fi
        sleep 2
        elapsed=$((elapsed + 2))
    done
    log "ComfyUI is up (pid $STARTED_COMFYUI_PID)."
}

stop_comfyui() {
    [[ -n "$STARTED_COMFYUI_PID" ]] || return 0
    log "Stopping ComfyUI (pid $STARTED_COMFYUI_PID)..."
    # setsid made it a process-group leader: stop uv and its python child.
    kill -TERM -- "-$STARTED_COMFYUI_PID" 2>/dev/null || kill -TERM "$STARTED_COMFYUI_PID" 2>/dev/null
    STARTED_COMFYUI_PID=""
}

# Checks in and prints the latest session as "<id> <state> <woken_at|->",
# "none" when there is none yet, or "unsupported" when the service predates
# GPU sessions. Prints nothing if SSH itself fails (e.g. Bitwarden vault
# locked), the container is not running, the DB stays locked or the call
# takes longer than CHECK_IN_TIMEOUT.
check_in() {
    timeout "$CHECK_IN_TIMEOUT" ssh -o BatchMode=yes -o ConnectTimeout=10 \
        -o ServerAliveInterval=15 -o ServerAliveCountMax=2 "$NAS_HOST" \
        docker exec -i "$NAS_CONTAINER" python - <<'PY' 2>/dev/null
import os, sqlite3
from datetime import datetime, timezone

# The service and its Telegram thread write the same DB: wait for their lock.
db = sqlite3.connect(os.environ.get("JOBS_DB_PATH", ".cache/jobs/state.db"), timeout=30)
try:
    db.execute(
        "INSERT INTO heartbeats (name, seen_at) VALUES ('gpu_host', ?) "
        "ON CONFLICT (name) DO UPDATE SET seen_at = excluded.seen_at",
        (datetime.now(timezone.utc).isoformat(),),
    )
    db.commit()
except sqlite3.OperationalError as e:
    if "no such table" not in str(e):
        raise
    print("unsupported")
    raise SystemExit
row = db.execute(
    "SELECT id, state, coalesce(woken_at, '-') FROM gpu_sessions "
    "ORDER BY id DESC LIMIT 1"
).fetchone()
print(" ".join(str(value) for value in row) if row else "none")
PY
}

# True when this PC booted after `$1`, the session's Wake-on-LAN time.
booted_after() {
    [[ "$1" != "-" ]] || return 1
    local woken boot
    woken=$(date -d "$1" +%s) || return 1
    boot=$(date -d "$(uptime -s)" +%s) || return 1
    (( boot >= woken ))
}

# Powers off after the countdown, unless a session newer than `$1` (the one
# that just ended) opened meanwhile: the service may have asked this PC,
# which still looked on, instead of waking it.
poweroff_after_countdown() {
    local finished_id=$1 reply session_id state _
    log "Powering off in ${POWEROFF_DELAY}s; stop this agent to cancel."
    command -v notify-send >/dev/null && notify-send -u critical "GPU session agent" \
        "Images done. Powering off in ${POWEROFF_DELAY}s (stop gpu-session-agent to cancel)." || true
    sleep "$POWEROFF_DELAY"
    reply=$(check_in)
    read -r session_id state _ <<<"${reply:-}"
    if [[ "$session_id" =~ ^[0-9]+$ ]] && (( session_id > finished_id )) && [[ "$state" != done ]]; then
        log "GPU session #$session_id opened meanwhile; staying on."
        return
    fi
    log "Powering off."
    systemctl poweroff
}

trap 'stop_comfyui; exit 130' INT TERM

log "GPU session agent watching $NAS_HOST:$NAS_CONTAINER every ${POLL_SECONDS}s."
while true; do
    reply=$(check_in)
    read -r session_id state woken_at <<<"${reply:-}"
    case "${session_id:-}" in
        "")
            log "Could not check in with $NAS_HOST:$NAS_CONTAINER; retrying."
            ;;
        unsupported)
            log "The service on $NAS_HOST has no GPU sessions yet; nothing to do."
            ;;
        none) ;;
        *)
            case "$state" in
                approved|running)
                    SERVED[$session_id]=1
                    start_comfyui
                    ;;
                paused)
                    SERVED[$session_id]=1
                    stop_comfyui
                    ;;
                done)
                    if [[ -n "${SERVED[$session_id]:-}" ]]; then
                        unset "SERVED[$session_id]"
                        log "GPU session #$session_id is done."
                        stop_comfyui
                        if (( POWEROFF )) && booted_after "$woken_at"; then
                            poweroff_after_countdown "$session_id"
                        fi
                    fi
                    ;;
            esac
            ;;
    esac
    sleep "$POLL_SECONDS"
done
