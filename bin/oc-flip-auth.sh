#!/usr/bin/env bash
# oc-flip-auth: restart the :4096 backend WITH OPENCODE_SERVER_PASSWORD enforced.
# Retries until enforcement is verified (unauth=401, auth=200). Then nudges
# control to resume. Designed to run detached: nohup ... &
set -u
PW="$(cat "$HOME/.config/opencode/.serve-auth")"
LOG=/tmp/oc-flip.log

for attempt in 1 2 3; do
  pkill -f "opencode serve --port 4096" 2>/dev/null
  sleep 2
  OPENCODE_SERVER_PASSWORD="$PW" nohup opencode serve --port 4096 >>/tmp/oc-serve.log 2>&1 &

  ok=0
  for i in $(seq 1 20); do
    code="$(curl -s -o /dev/null -w '%{http_code}' -u "opencode:$PW" http://127.0.0.1:4096/session)"
    [ "$code" = "200" ] && { ok=1; break; }
    sleep 1
  done
  noauth="$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:4096/session)"
  health="$(curl -s -o /dev/null -w '%{http_code}' -u "opencode:$PW" http://127.0.0.1:4096/global/health)"
  echo "$(date '+%F %T') attempt=$attempt authed=$code noauth=$noauth health=$health" >>"$LOG"

  if [ "$ok" = "1" ] && [ "$noauth" = "401" ]; then
    ctrl="$(curl -s -u "opencode:$PW" http://127.0.0.1:4096/session | python3 -c '
import json,sys
ss=json.load(sys.stdin)
print(next((s["id"] for s in ss if not s.get("parentID") and "control" in ((s.get("title") or "")+(s.get("slug") or "")).lower()), ""))')"
    if [ -n "$ctrl" ]; then
      curl -s -u "opencode:$PW" -X POST "http://127.0.0.1:4096/session/$ctrl/message" \
        -H 'Content-Type: application/json' \
        -d '{"providerID":"opencode","modelID":"x-preview-f-free","parts":[{"type":"text","text":"[oc-hub] Backend restarted WITH auth enforced (unauth=401 verified). Trusted control-plane scripts are credentialed; model agents must not query the API or read credentials. Resume queue through the normal ownership and Task boundaries."}]}' >/dev/null
      echo "$(date '+%F %T') nudge sent to $ctrl" >>"$LOG"
    fi
    exit 0
  fi
  sleep 3
done
echo "$(date '+%F %T') FAILED after 3 attempts" >>"$LOG"
exit 1
