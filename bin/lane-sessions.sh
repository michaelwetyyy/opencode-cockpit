#!/usr/bin/env bash
# Creates the standing lane sessions via the opencode server API. Each
# workspace has one visible primary plus two headless capacity replicas.
# Idempotent: existing titles are skipped.
#
# Usage:   lane-sessions.sh [port]      (default 4096)
# Prereq:  opencode TUI or `opencode serve` running; for a stable port start
#          the TUI with `opencode --port 4096` or use `opencode serve --port 4096`.
set -euo pipefail

PORT="${1:-4096}"
BASE="http://127.0.0.1:${PORT}"

lanes=(
  "control:ox-alpha"
  "work:th-orchestrator"
  "work-2:th-orchestrator"
  "work-3:th-orchestrator"
  "homelab:homelab-orchestrator"
  "homelab-2:homelab-orchestrator"
  "homelab-3:homelab-orchestrator"
  "personal:org-orchestrator"
  "personal-2:org-orchestrator"
  "personal-3:org-orchestrator"
  "hands-off:auto"
)

PW=""; [ -r "$HOME/.config/opencode/.serve-auth" ] && PW="$(cat "$HOME/.config/opencode/.serve-auth")"
A=(); [ -n "$PW" ] && A=(-H "Authorization: Basic $(printf 'opencode:%s' "$PW" | base64)")
existing="$(curl -fsS "${A[@]}" "$BASE/session" | python3 -c 'import sys,json; print("\n".join(s.get("title") or "" for s in json.load(sys.stdin)))')"

for entry in "${lanes[@]}"; do
  title="${entry%%:*}"
  agent="${entry##*:}"
  if grep -Fxq "$title" <<<"$existing"; then
    echo "= exists: $title ($agent)"
  else
    curl -fsS "${A[@]}" -X POST "$BASE/session" -d "{\"title\":\"$title\"}" >/dev/null
    echo "+ created: $title ($agent)"
  fi
done

echo "Primary sessions stay in the rig; replicas are available through oc-dispatch-pool.sh."
