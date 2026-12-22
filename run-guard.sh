#!/bin/bash
# Start strata-guard in the background for one A/B arm, then stop it.
#   run-guard.sh start MODE LABEL [THINK_CAP]   MODE: off | guard | life; the log goes to logs/guard-LABEL.jsonl
#   run-guard.sh stop
#   run-guard.sh status                         the proxy's own view: requests, life, interventions, holds
# Live control of a running build (the proxy reads it before every request; see strata_guard.py):
#   run-guard.sh hold                           pause: requests wait, the model sees nothing (clean)
#   run-guard.sh resume                         end the pause
#   run-guard.sh note "TEXT"                    add TEXT once to the model's next step (an INTERVENTION, logged)
#   run-guard.sh end "REASON"                   end the build cleanly at its next step (an INTERVENTION, logged)
#   run-guard.sh toolcheck                      exit 3 and show the error if one of our tools broke and the build is held
# When one of OUR tools breaks (MCP, screenshot, browser eval), the proxy holds the build by itself and writes
# CONTROL.toolbroken. Fix the tool, then resume (and optionally note "the tool is fixed, call it again" first).
HERE=$(cd "$(dirname "$0")" && pwd)
LOGDIR=${GUARD_LOGDIR:-$HERE/logs}   # where guard-LABEL.jsonl logs go
PIDF=${GUARD_PIDF:-/tmp/strata-guard-$USER.pid}
PORT=${GUARD_PORT:-8161}
CTL=${GUARD_CTL:-/tmp/strata-guard-$USER.control.json}
HOLDF=${GUARD_HOLD_FILE:-/tmp/strata-guard-$USER.hold}   # exists while a hold is on (the build's cap clock stops)
ctl_set() {                        # merge KEY=JSON into the control file atomically
  python3 - "$CTL" "$1" "$2" <<'PY'
import json, os, sys
path, key, val = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
try:
    d = json.load(open(path))
except (OSError, ValueError):
    d = {}
d[key] = val
tmp = path + ".tmp"
json.dump(d, open(tmp, "w"))
os.replace(tmp, path)
PY
}
stop_pid() {                       # stop one guard process and wait until it has exited
  local pid=$1
  case "$(ps -o args= -p "$pid" 2>/dev/null)" in
    *strata_guard.py*) ;;
    *) echo "pid $pid is not strata-guard: not stopping it"; return 0 ;;
  esac
  kill "$pid" 2>/dev/null || return 0
  for _ in $(seq 1 20); do kill -0 "$pid" 2>/dev/null || return 0; sleep 0.25; done
  kill -9 "$pid" 2>/dev/null; return 0
}
case "${1:-}" in
  start)
    [ -n "${2:-}" ] && [ -n "${3:-}" ] || { echo "usage: $0 start MODE LABEL [THINK_CAP]"; exit 2; }
    if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; then echo "already running (pid $(cat "$PIDF")): stop it first"; exit 1; fi
    if ss -ltnH "sport = :$PORT" | grep -q .; then echo "port $PORT is already in use by another program: not starting"; exit 1; fi
    mkdir -p "$LOGDIR"; LOG="$LOGDIR/guard-$3.jsonl"; OUT="$LOGDIR/guard-$3.out"
    rm -f "$CTL" "$HOLDF" "$CTL.toolbroken"          # no stale commands from an earlier run
    if [ -s "$LOG" ]; then mv "$LOG" "$LOG.prev-$(date +%Y%m%d-%H%M%S)"; echo "note: an older log for this label was moved aside"; fi
    setsid -f python3 "$HERE/strata_guard.py" --mode "$2" --run "$3" --think-cap "${4:-4096}" --port "$PORT" \
      --control "$CTL" --hold-file "$HOLDF" --pause-on-tool-error --tool-pause-max "${GUARD_TOOL_PAUSE_MAX:-300}" --log "$LOG" \
      ${GUARD_NO_TIGHTEN:+--no-tighten} ${GUARD_SAMPLING:+--sampling "$GUARD_SAMPLING"} ${GUARD_SAMPLING_OVERRIDE:+--sampling-override} --capture-dir "${GUARD_CAPTURE_DIR:-$(dirname "$LOG")/capture/$3}" > "$OUT" 2>&1
    for _ in $(seq 1 40); do
      pid=$(pgrep -f "[s]trata_guard.py --mode $2 --run $3 " | head -1)
      if [ -n "$pid" ] && grep -q "strata-guard $2 on http://127.0.0.1:$PORT" "$OUT" 2>/dev/null \
         && ss -ltnpH "sport = :$PORT" | grep -q "pid=$pid,"; then
        echo "$pid" > "$PIDF"; echo "strata-guard $2 ($3) on :$PORT, pid $pid, log $LOG"; exit 0
      fi
      sleep 0.25
    done
    [ -n "$pid" ] && stop_pid "$pid"
    echo "strata-guard did not come up; see $OUT"; exit 1 ;;
  stop)
    if [ -f "$PIDF" ]; then stop_pid "$(cat "$PIDF")"; rm -f "$PIDF"; echo "stopped"; else echo "not running"; fi ;;
  status)
    if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; then
      ps -o args= -p "$(cat "$PIDF")"; curl -s -m 3 "http://127.0.0.1:$PORT/guard/status"; echo
    else echo "not running"; fi ;;
  hold)   touch "$HOLDF"; ctl_set hold true;  echo "hold set: requests wait until 'resume'" ;;
  resume) ctl_set hold false; rm -f "$HOLDF"; echo "resumed" ;;
  toolcheck) if [ -f "$CTL.toolbroken" ]; then echo "TOOL BROKEN, build held:"; cat "$CTL.toolbroken"; echo; exit 3; else echo "tools ok"; fi ;;
  note)   [ -n "${2:-}" ] || { echo "usage: $0 note TEXT"; exit 2; }
          ctl_set note "$(python3 -c 'import json,sys,time; print(json.dumps({"id": "n%d" % time.time(), "text": sys.argv[1]}))' "$2")"
          echo "note queued for the next step (logged as an intervention)" ;;
  end)    ctl_set end "$(python3 -c 'import json,sys,time; print(json.dumps({"id": "e%d" % time.time(), "reason": sys.argv[1]}))' "${2:-operator}")"
          echo "the build ends at its next step (logged as an intervention)" ;;
  *) sed -n '2,14p' "$0"; exit 2 ;;
esac
