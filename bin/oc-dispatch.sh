#!/usr/bin/env bash
# oc-dispatch: fire-and-forget prompt to a persistent worker session.
# usage: oc-dispatch.sh <session-id> <agent> <scope> <owner> <prompt text...>
# Always pins the model explicitly to the configured fleet default, so
# workers never inherit stale birth-models across migrations.
# Claims the exact durable scope before transport and fails closed on any
# existing claim. The agent is positional and mandatory so direct dispatches
# cannot silently fall back to `auto`.
# When invoked from Codex Desktop, records a completion callback to the current
# Codex task. The watcher consumes it only after the exact scope is released.
set -euo pipefail
[ $# -ge 5 ] || {
  echo "usage: oc-dispatch.sh <session-id> <agent> <scope> <owner> <prompt...>" >&2
  exit 2
}
SID="$1"
AGENT="$2"
SCOPE="$3"
OWNER="$4"
shift 4
PROMPT="$*"
THREAD_ID="${CODEX_THREAD_ID:-}"

[[ "$AGENT" =~ ^[a-z0-9][a-z0-9._-]{1,79}$ ]] || {
  echo "invalid agent: $AGENT" >&2
  exit 2
}
[[ "$OWNER" =~ ^[a-z0-9][a-z0-9._-]{1,79}$ ]] || {
  echo "invalid owner: $OWNER" >&2
  exit 2
}

OWNERSHIP="$HOME/.config/opencode/bin/oc-ownership.py"
SUMMARY="${OC_SUMMARY:-$PROMPT}"
SUMMARY="${SUMMARY//$'\n'/ }"
SUMMARY="${SUMMARY:0:500}"
claim_args=(claim --strict --scope "$SCOPE" --owner "$OWNER"
  --agent "$AGENT" --session "$SID" --summary "$SUMMARY")
if [ -n "$THREAD_ID" ]; then
  claim_args+=(--thread "$THREAD_ID")
fi

claim_output="$("$OWNERSHIP" "${claim_args[@]}")" || {
  rc=$?
  echo "dispatch refused: durable ownership claim failed" >&2
  exit "$rc"
}
echo "$claim_output"

DISPATCH_PROMPT="$(printf '%s\n' \
  '<opencode_dispatch version="1">' \
  'ownership=preclaimed' \
  "scope=$SCOPE" \
  "owner=$OWNER" \
  "agent=$AGENT" \
  "session=$SID" \
  "thread=$THREAD_ID" \
  'Verify this exact ownership tuple with oc-ownership.py verify before routing.' \
  'Do not claim the top-level scope again. Keep it through nested work.' \
  'Release it only after final consolidation, or as blocked/cancelled on pre-work failure.' \
  '</opencode_dispatch>' \
  '' \
  "$PROMPT")"

DEFAULT_MODEL="$(python3 - <<'PYEOF'
import base64, json, os, urllib.request
try:
    pw = open(os.path.expanduser("~/.config/opencode/.serve-auth")).read().strip()
    token = base64.b64encode(f"opencode:{pw}".encode()).decode()
    req = urllib.request.Request(
        "http://127.0.0.1:4096/config",
        headers={"Authorization": f"Basic {token}"})
    with urllib.request.urlopen(req, timeout=5) as r:
        cfg = json.loads(r.read().decode())
    model = cfg.get("model") or ""
except Exception:
    model = ""
print(model if "/" in model else "opencode/x-preview-f-free")
PYEOF
)"
PROV="${DEFAULT_MODEL%%/*}"
MID="${DEFAULT_MODEL#*/}"
set +e
python3 - "$SID" "$DISPATCH_PROMPT" "$PROV" "$MID" "$AGENT" \
  "$SCOPE" "$OWNER" "$THREAD_ID" <<'EOF'
import base64, json, os, sys, tempfile, time, urllib.request
sid, prompt, provider, model, agent, scope, owner, thread = sys.argv[1:9]
callback_file = os.path.expanduser("~/.config/opencode/.oc-codex-callbacks.json")
thread_id = thread.strip()

def callback_state():
    try:
        with open(callback_file) as f:
            callbacks = json.load(f)
        return callbacks if isinstance(callbacks, dict) else {}
    except Exception:
        return {}

def write_callbacks(callbacks):
    os.makedirs(os.path.dirname(callback_file), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".oc-callbacks-", dir=os.path.dirname(callback_file))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(callbacks, f, sort_keys=True)
        os.replace(tmp, callback_file)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass

def record_callback():
    if not thread_id:
        return None
    callbacks = callback_state()
    entry = {
        "thread_id": thread_id,
        "registered_at_ms": int(time.time() * 1000),
        "scope": scope,
        "owner": owner,
        "agent": agent,
        "session": sid,
    }
    callbacks[sid] = entry
    write_callbacks(callbacks)
    return entry

def clear_callback(entry):
    if not entry:
        return
    callbacks = callback_state()
    if callbacks.get(sid) == entry:
        callbacks.pop(sid, None)
        write_callbacks(callbacks)

callback_entry = record_callback()
pw = open(os.path.expanduser("~/.config/opencode/.serve-auth")).read().strip()
token = base64.b64encode(f"opencode:{pw}".encode()).decode()
body_obj = {
    "parts": [{"type": "text", "text": prompt}],
    "model": {"providerID": provider, "modelID": model},
}
if agent:
    body_obj["agent"] = agent
body = json.dumps(body_obj).encode()
req = urllib.request.Request(
    f"http://127.0.0.1:4096/session/{sid}/prompt_async",
    data=body, headers={"Content-Type": "application/json",
                        "Authorization": f"Basic {token}"}, method="POST")
try:
    with urllib.request.urlopen(req, timeout=15) as r:
        callback = f"; callback={thread_id}" if thread_id else ""
        print(f"dispatched to {sid} [{provider}/{model}]: HTTP {r.status}{callback}")
except Exception:
    clear_callback(callback_entry)
    raise
EOF
rc=$?
set -e
if [ "$rc" -ne 0 ]; then
  release_args=(release --scope "$SCOPE" --owner "$OWNER" --agent "$AGENT"
    --session "$SID" --result cancelled)
  if [ -n "$THREAD_ID" ]; then
    release_args+=(--thread "$THREAD_ID")
  fi
  "$OWNERSHIP" "${release_args[@]}" >/dev/null 2>&1 || true
  echo "dispatch transport failed; durable claim released as cancelled" >&2
  exit "$rc"
fi
