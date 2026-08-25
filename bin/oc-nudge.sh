#!/usr/bin/env bash
# oc-nudge: send one operator-authorized revival prompt into an opencode session.
# Trusted control-plane wrapper — agents invoke THIS; the script talks to :4096.
#
# usage: oc-nudge.sh <exact-session-title | ses_id...> [custom-text]
# env:   NUDGE_TEXT (overrides built-in default)
set -u
PW="$(cat "$HOME/.config/opencode/.serve-auth")"
AUTH=(-u "opencode:$PW")
BASE="http://127.0.0.1:4096"

TEXT="${NUDGE_TEXT:-OPERATOR-AUTHORIZED REVIVAL — the operator has ordered another revival attempt. Resume immediately: check your todo list, complete the pending step, and produce visible output now. If genuinely blocked, reply stating the exact blocker.}"
[ $# -ge 2 ] && TEXT="$2"

for TARGET in "$1"; do
  SID=""
  case "$TARGET" in
    ses_*) SID="$TARGET" ;;
    *)
      SID=$(curl -s "${AUTH[@]}" "$BASE/session" | python3 -c '
import json,sys
want=sys.argv[1]
ss=json.load(sys.stdin)
hits=[s["id"] for s in ss if s.get("title")==want]
if not hits:
    pref=[s for s in ss if (s.get("title") or "").startswith(want)]
    if len(pref)==1: hits=[pref[0]["id"]]
print(hits[0] if len(hits)==1 else "")' "$TARGET")
      ;;
  esac
  if [ -z "$SID" ]; then
    echo "NOTFOUND $TARGET"
    continue
  fi
  PAYLOAD=$(TEXT="$TEXT" python3 -c '
import json,os
print(json.dumps({"providerID":"opencode","modelID":"x-preview-f-free",
                  "parts":[{"type":"text","text":os.environ["TEXT"]}]}))')
  # -m 90: endpoint blocks until generation starts; timeout usually means ACCEPTED.
  if curl -s ${AUTH[@]} -m 90 -X POST "$BASE/session/$SID/message" \
       -H 'Content-Type: application/json' -d "$PAYLOAD" >/dev/null 2>&1; then
    echo "NUDGED $TARGET -> $SID"
  else
    echo "SENT-TIMEOUT $TARGET -> $SID (likely accepted; verify via cockpit)"
  fi
done
