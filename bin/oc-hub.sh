#!/usr/bin/env bash
# oc-hub: bonded cockpit pane.
#  - Runs ONLY while the rig session is attached (pauses when you detach)
#  - Relays cockpit NOTIFY events as macOS notifications
#  - Watchdog: restarts the :4096 backend and revives dead lane panes
PORT="${1:-4096}"
COCKPIT="$HOME/.config/opencode/bin/oc-cockpit.py"
REGISTRY="$HOME/.config/opencode/.rig-panes.json"
VIEW="live"
FILTER="all"

notify() {
  osascript -e "display notification \"$2\" with title \"Fleet · $1\"" >/dev/null 2>&1 || true
}

PW=""; [ -r "$HOME/.config/opencode/.serve-auth" ] && PW="$(cat "$HOME/.config/opencode/.serve-auth")"
AUTH=()
[ -n "$PW" ] && AUTH=(-H "Authorization: Basic $(printf 'opencode:%s' "$PW" | base64)")

# Event-driven refresh: kicker touches the trigger file on fleet state
# transitions; the post-render wait wakes early when it updates.
TRIGGER="$HOME/.config/opencode/.cockpit-trigger"
KICKER_PID=""
start_kicker() {
  [ -n "$KICKER_PID" ] && return 0
  python3 "$HOME/.config/opencode/bin/oc-kicker.py" "$PORT" >/dev/null 2>&1 &
  KICKER_PID=$!
}
trap '[ -n "$KICKER_PID" ] && kill "$KICKER_PID" 2>/dev/null' EXIT
trigger_newer_than() { # $1 = reference mtime epoch
  local m; m=$(stat -f %m "$TRIGGER" 2>/dev/null || echo 0)
  [ "${m%%.*}" -gt "${1%%.*}" ] 2>/dev/null
}

# wait_tick: up to MAXWAIT secs, waking early on keypress or trigger update.
# Sets global KEY to the pressed key ("" if woken by timer/trigger).
MAXWAIT=10
KEY=""
wait_tick() {
  local ref i
  ref=$(stat -f %m "$TRIGGER" 2>/dev/null || echo 0)
  KEY=""
  for i in $(seq 1 $((MAXWAIT * 2))); do
    if IFS= read -r -n 1 -t 0.5 KEY </dev/tty 2>/dev/null; then
      [ -n "$KEY" ] && return 0
    fi
    if trigger_newer_than "$ref"; then
      sleep 1   # let bursts settle before re-rendering
      return 0
    fi
  done
}

watchdog_status() {
  if ! curl -fsS "${AUTH[@]+"${AUTH[@]}"}" "http://127.0.0.1:${PORT}/global/health" >/dev/null 2>&1; then
    [ -n "$PW" ] && export OPENCODE_SERVER_PASSWORD="$PW"
    nohup opencode serve --port "$PORT" >> /tmp/oc-serve.log 2>&1 &
    notify "backend down" ":${PORT} restarted automatically"
    echo "backend was down -> restarted"
  fi
  [ -f "$REGISTRY" ] || return 0
  REGISTRY="$REGISTRY" PORT="$PORT" python3 <<'EOF'
import json, os, subprocess, sys
reg = json.load(open(os.environ["REGISTRY"]))
port = os.environ["PORT"]
for slot, ent in reg.items():
    if slot == "hub":
        continue
    pid, cmd = ent["id"], ent["cmd"]
    try:
        dead = subprocess.run(["tmux", "display-message", "-p", "-t", pid, "#{pane_dead}"],
                              capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        continue
    if dead == "1":
        subprocess.run(["tmux", "respawn-pane", "-k", "-t", pid, cmd], timeout=10)
        print(f"REVIVED:{slot}")
EOF
}

start_kicker

while true; do
  attached="$(tmux display-message -p -t rig '#{session_attached}' 2>/dev/null || echo 0)"
  if [ "${attached:-0}" = "0" ]; then
    sleep 20
    continue
  fi

  wrev="$(watchdog_status)"

  out="$(python3 "$COCKPIT" "$VIEW" "$PORT" "$FILTER" 2>&1)"
  clear
  echo "── Fleet cockpit · :${PORT} · $(date '+%H:%M:%S') · view:${VIEW} filter:${FILTER} ──"
  echo
  echo "$out" | grep -v '^NOTIFY|'

  # Only needs-user-attention events become macOS notifications; routine
  # DONE/RETRY/HUNG/ZOMBIE are handled autonomously by nudge/zombie-abort.
  while IFS='|' read -r _ kind label msg; do
    [ -z "$kind" ] && continue
    notify "$kind · $label" "$msg"
  done <<< "$(echo "$out" | grep -E '^NOTIFY\|(STUCK|ABORTFAIL)')"

  status=""
  [ -n "$wrev" ] && status="[watchdog] $(echo "$wrev" | tr '\n' ' ')"
  printf "\033[2m%s\033[0m\n" "[v] view · [l] live · [b] board · [a] active-only · [q] quit ${status}"

  key=""
  wait_tick
  key="$KEY"
  case "$key" in
    v) [ "$VIEW" = "live" ] && VIEW="board" || VIEW="live" ;;
    l) VIEW="live" ;;
    b) VIEW="board" ;;
    a) [ "$FILTER" = "all" ] && FILTER="active" || FILTER="all" ;;
    q) exit 0 ;;
  esac
done
