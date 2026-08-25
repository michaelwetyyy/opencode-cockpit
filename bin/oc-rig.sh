#!/usr/bin/env bash
# oc-rig: 6-pane tmux dashboard in a fixed 3-column x 2-row grid.
#   ┌──────────┬─────────────────┬──────────────────┐
#   │ hub      │ control         │ work       │
#   ├──────────┼─────────────────┼──────────────────┤
#   │ homelab  │ personal        │ hands-off        │
#   └──────────┴─────────────────┴──────────────────┘
# Each lane pane is a full TUI bound to its own session AND agent.
# DRY_RUN=1 oc-rig.sh  — print the plan without launching anything.
set -euo pipefail

BIN_DIR="$(cd "$(dirname "$0")" && pwd)"
DRY="${DRY_RUN:-0}"
PORT=4096

need() { command -v "$1" >/dev/null || { echo "oc-rig: missing dependency: $1" >&2; exit 1; }; }
need tmux; need python3; need opencode; need curl

lane_id() { # $1 = session title -> prints session id or empty
  opencode session list --format json -n 500 | TITLE="$1" python3 -c '
import sys, os, json
wanted = os.environ["TITLE"]
try:
    sessions = json.load(sys.stdin)
except Exception:
    sessions = []
print(next((s["id"] for s in sessions if s.get("title") == wanted), ""))
'
}

cd ~

# Single-build lock: concurrent oc-rig runs interleave splits into one session.
# PID-stamped: a lock owned by a dead process is stolen immediately.
LOCK="/tmp/oc-rig.lock"
acquire_lock() {
  if mkdir "$LOCK" 2>/dev/null; then
    echo $$ > "$LOCK/pid"
    trap 'rm -rf "$LOCK" 2>/dev/null || true' EXIT
    return 0
  fi
  owner="$(cat "$LOCK/pid" 2>/dev/null || echo "")"
  if [ -n "$owner" ] && ! kill -0 "$owner" 2>/dev/null; then
    rm -rf "$LOCK"
    mkdir "$LOCK" && echo $$ > "$LOCK/pid"
    trap 'rm -rf "$LOCK" 2>/dev/null || true' EXIT
    return 0
  fi
  return 1
}
if ! acquire_lock; then
  echo "oc-rig: another build is running (pid $(cat "$LOCK/pid" 2>/dev/null))" >&2
  exit 1
fi

# The cockpit needs the server API (todos, states, children).
BASE="http://127.0.0.1:${PORT}"
RPW=""; [ -r "$HOME/.config/opencode/.serve-auth" ] && RPW="$(cat "$HOME/.config/opencode/.serve-auth")"
healthy() {
  local a=()
  [ -n "$RPW" ] && a=(-H "Authorization: Basic $(printf 'opencode:%s' "$RPW" | base64)")
  curl -fsS ${a+"${a[@]}"} "$BASE/global/health" >/dev/null 2>&1
}
if ! healthy; then
  OPENCODE_SERVER_PASSWORD="$RPW" nohup opencode serve --port "$PORT" > /tmp/oc-serve.log 2>&1 &
  for _ in $(seq 1 40); do healthy && break; sleep 0.5; done
fi

# Resolve all lanes up front so DRY_RUN can print the full plan.
slots=(
  "control|ox-alpha"
  "work|th-orchestrator"
  "homelab|homelab-orchestrator"
  "personal|org-orchestrator"
  "hands-off|auto"
)
cmds=()
for slot in "${slots[@]}"; do
  title="${slot%%|*}"; agent="${slot##*|}"
  id="$(lane_id "$title")"
  if [ -n "$id" ]; then
    cmds+=("opencode --session ${id} --agent ${agent}")
    [ "$DRY" = "1" ] && echo "  slot: $title [$agent] -> $id"
  else
    cmds+=("echo 'oc-rig: lane [$title] has no session yet. Run lane-sessions.sh or rename one (ctrl+r), then re-run oc-rig.'; exec zsh")
    [ "$DRY" = "1" ] && echo "  slot: $title [$agent] -> MISSING (shell placeholder)"
  fi
done

if [ "$DRY" = "1" ]; then
  echo "DRY RUN complete — nothing launched."
  exit 0
fi

# Detached sessions default to 80x24 — clamp to a sane floor.
W="${OC_RIG_W:-$(tput cols 2>/dev/null || echo 220)}"
H="${OC_RIG_H:-$(tput lines 2>/dev/null || echo 54)}"
[ "${W:-0}" -lt 200 ] 2>/dev/null && W=220
[ "${H:-0}" -lt 48 ] 2>/dev/null && H=54

# Warn about in-flight turns this rebuild will interrupt. The cockpit's
# dead-turn auto-resume re-nudges them afterwards, but expect re-work.
BUSY="$(curl -fsS -u "opencode:$(cat "$HOME/.config/opencode/.serve-auth" 2>/dev/null)" \
  http://127.0.0.1:${PORT}/session/status 2>/dev/null \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print(sum(1 for v in d.values() if v.get("type")=="busy"))' 2>/dev/null || echo 0)"
[ "${BUSY:-0}" -gt 0 ] && echo "oc-rig: WARNING — ${BUSY} session(s) mid-turn will be interrupted by this rebuild (auto-resume will re-nudge them)." >&2

tmux kill-session -t rig 2>/dev/null || true
# new-session births the tmux server if none exists (stale sockets are
# replaced automatically) — global options must come AFTER it.
tmux new-session -d -s rig -n lanes -c ~ -x "$W" -y "$H" "$BIN_DIR/oc-hub.sh" "$PORT"
# Scrollable cockpit: mouse wheel enters copy-mode, generous history.
tmux set -g mouse on 2>/dev/null || true
tmux set -g history-limit 50000 2>/dev/null || true
# Fleet shutdown binding: destroying the rig session stops EVERYTHING,
# including the headless backend that drives worker generations.
tmux set-hook -t rig session-closed 'run-shell "pkill -f \"opencode serve --port 4096\" || true"' 2>/dev/null || true
HUB="$(tmux display-message -p -t rig '#{pane_id}')"

# Three columns: split hub rightward twice, capturing new pane ids.
# Stagger boots so concurrent startups don't race on session storage.
CTL="$(tmux split-window -h -t "$HUB" -c ~ -P -F '#{pane_id}' "${cmds[0]}")"
sleep 0.4
BRD="$(tmux split-window -h -t "$CTL" -c ~ -P -F '#{pane_id}' "${cmds[1]}")"
sleep 0.4
HOM="$(tmux split-window -v -t "$HUB" -c ~ -P -F '#{pane_id}' "${cmds[2]}")"
sleep 0.4
PER="$(tmux split-window -v -t "$CTL" -c ~ -P -F '#{pane_id}' "${cmds[3]}")"
sleep 0.4
HND="$(tmux split-window -v -t "$BRD" -c ~ -P -F '#{pane_id}' "${cmds[4]}")"

# Pane registry: the hub watchdog reads this to revive dead panes.
REGISTRY="$HOME/.config/opencode/.rig-panes.json" HUB_ID="$HUB" CTL_ID="$CTL" \
BRD_ID="$BRD" HOM_ID="$HOM" PER_ID="$PER" HND_ID="$HND" \
C0="${cmds[0]}" C1="${cmds[1]}" C2="${cmds[2]}" C3="${cmds[3]}" C4="${cmds[4]}" \
python3 <<'EOF'
import json, os
hub = os.environ["HUB_ID"]
registry = {
    "control":  {"id": os.environ["CTL_ID"], "cmd": os.environ["C0"]},
    "board":    {"id": os.environ["BRD_ID"], "cmd": os.environ["C1"]},
    "homelab":  {"id": os.environ["HOM_ID"], "cmd": os.environ["C2"]},
    "personal": {"id": os.environ["PER_ID"], "cmd": os.environ["C3"]},
    "handsoff": {"id": os.environ["HND_ID"], "cmd": os.environ["C4"]},
}
path = os.path.expanduser("~/.config/opencode/.rig-panes.json")
json.dump(registry, open(path, "w"), indent=1)
EOF

# Equalize the three column widths (a column shares width top/bottom).
COL=$((W / 3))
tmux resize-pane -t "$HUB" -x "$COL" 2>/dev/null || true
tmux resize-pane -t "$CTL" -x "$COL" 2>/dev/null || true

echo "oc-rig: rig built (3x2 grid, ${W}x${H})." >&2
exec tmux attach-session -t rig
