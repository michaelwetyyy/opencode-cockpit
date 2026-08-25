#!/usr/bin/env bash
# Dispatch one task to exactly one idle workspace orchestrator.
# usage: oc-dispatch-pool.sh <work|homelab|organisation> <scope> <prompt...>
# Set OC_POOL_DRY_RUN=1 to print the selected slot without dispatching.
set -euo pipefail

[ $# -ge 3 ] || {
  echo "usage: oc-dispatch-pool.sh <work|homelab|organisation> <scope> <prompt...>" >&2
  exit 2
}

workspace="$1"
scope="$2"
shift 2
prompt="$*"

case "$workspace" in
  work)
    agent="th-orchestrator"
    titles="work,work-2,work-3"
    ;;
  homelab|home-lab)
    workspace="homelab"
    agent="homelab-orchestrator"
    titles="homelab,homelab-2,homelab-3"
    ;;
  organisation|organization|personal)
    workspace="organisation"
    agent="org-orchestrator"
    titles="personal,personal-2,personal-3"
    ;;
  *)
    echo "unknown workspace: $workspace" >&2
    exit 2
    ;;
esac

lock="${TMPDIR:-/tmp}/oc-dispatch-pool-${workspace}.lock"
if ! mkdir "$lock" 2>/dev/null; then
  echo "workspace dispatch already in progress: $workspace" >&2
  exit 75
fi
trap 'rmdir "$lock" 2>/dev/null || true' EXIT

selection="$(python3 - "$titles" <<'PYEOF'
import base64
import json
import os
import sys
import urllib.request

titles = sys.argv[1].split(",")
pw = open(os.path.expanduser("~/.config/opencode/.serve-auth")).read().strip()
token = base64.b64encode(f"opencode:{pw}".encode()).decode()
headers = {"Authorization": f"Basic {token}"}

def get(path):
    req = urllib.request.Request("http://127.0.0.1:4096" + path, headers=headers)
    with urllib.request.urlopen(req, timeout=5) as response:
        return json.loads(response.read().decode())

try:
    callbacks = json.load(open(os.path.expanduser(
        "~/.config/opencode/.oc-codex-callbacks.json")))
    if not isinstance(callbacks, dict):
        callbacks = {}
except Exception:
    callbacks = {}

sessions = {s.get("title"): s for s in get("/session") if s.get("title") in titles}
missing = [title for title in titles if title not in sessions]
if missing:
    raise SystemExit("missing workspace slots: " + ", ".join(missing))

statuses = get("/session/status") or {}
candidates = []
for order, title in enumerate(titles):
    session = sessions[title]
    sid = session["id"]
    if (statuses.get(sid) or {}).get("type") == "busy" or sid in callbacks:
        continue
    updated = int((session.get("time") or {}).get("updated") or 0)
    candidates.append((updated, order, sid, title))

if not candidates:
    raise SystemExit(75)

_, _, sid, title = min(candidates)
print(f"{sid}\t{title}")
PYEOF
)" || {
  rc=$?
  if [ "$rc" -eq 75 ]; then
    echo "all three $workspace orchestrators are busy or awaiting completion delivery" >&2
  fi
  exit "$rc"
}

sid="${selection%%$'\t'*}"
title="${selection#*$'\t'}"
if [ "${OC_POOL_DRY_RUN:-0}" = "1" ]; then
  echo "$workspace -> $title ($sid) [$agent]"
  exit 0
fi

echo "routing $workspace task to $title"
"$HOME/.config/opencode/bin/oc-dispatch.sh" \
  "$sid" "$agent" "$scope" "$title" "$prompt"
