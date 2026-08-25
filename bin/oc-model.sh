#!/usr/bin/env bash
# oc-model: switch the fleet-wide model/variant in one command.
#
#   oc-model                          show current model/variant
#   oc-model <provider/model> [variant]
#     e.g. oc-model openrouter/stealth/ox-alpha max
#          oc-model opencode/x-preview-f-free max
#
# Touches:
#   opencode.jsonc   -> top-level "model"/"variant" + agent.auto block
#   agents/*.md      -> frontmatter "model:"/"variant:" (all agents)
#   opencode.db      -> flips EVERY existing session's pinned model
#                       (backup saved first; server restarted with auth)
#
# In-flight turns finish on the old model; new turns pick up the new one
# after the lanes restart (re-run oc-rig.sh).
set -euo pipefail
CFG="$HOME/.config/opencode/opencode.jsonc"
AGENTS="$HOME/.config/opencode/agents"
DB="$HOME/.local/share/opencode/opencode.db"
AUTH="$HOME/.config/opencode/.serve-auth"

if [ $# -eq 0 ]; then
  echo "current settings:"
  grep -n '"model"\|"variant"' "$CFG" | head -4
  echo "agents: $(grep -l '^model:' "$AGENTS"/*.md 2>/dev/null | wc -l | tr -d ' ') files pinned"
  exit 0
fi

MODEL="$1"
VARIANT="${2:-max}"
NEWJSON="{\"id\":\"$MODEL\",\"providerID\":\"${MODEL%%/*}\",\"variant\":\"$VARIANT\"}"

python3 - "$CFG" "$MODEL" "$VARIANT" <<'EOF'
import re, sys
path, model, variant = sys.argv[1], sys.argv[2], sys.argv[3]
s = open(path).read()
s, n1 = re.subn(r'("model"\s*:\s*")[^"]+(")', r'\g<1>' + model + r'\2', s)
s, n2 = re.subn(r'("variant"\s*:\s*")[^"]+(")', r'\g<1>' + variant + r'\2', s)
open(path, "w").write(s)
print(f"opencode.jsonc: {n1} model + {n2} variant fields updated")
EOF

COUNT=0
for f in "$AGENTS"/*.md; do
  if grep -q '^model:' "$f"; then
    sed -i '' -E "s|^model:.*|model: $MODEL|; s|^variant:.*|variant: $VARIANT|" "$f"
    COUNT=$((COUNT + 1))
  fi
done
echo "agents: $COUNT frontmatters updated"

# --- live-session flip via opencode.db ---
PW="$(cat "$AUTH" 2>/dev/null || true)"
MISMATCH="$(sqlite3 "$DB" "SELECT count(*) FROM session WHERE model IS NOT NULL AND model != '$NEWJSON';" 2>/dev/null || echo '?')"
CURMODEL="$(grep -m1 '"model"' "$CFG" | sed -E 's/.*"model"\s*:\s*"([^"]+)".*/\1/')"

if [ "$MISMATCH" = "0" ]; then
  echo "db: all sessions already pinned to $MODEL/$VARIANT — no restart needed"
else
  BK="$DB.backup-$(date +%Y%m%d-%H%M%S)"
  cp "$DB" "$BK"
  echo "db: backup -> $BK"
  pkill -f "opencode serve --port 4096" 2>/dev/null || true
  sleep 3
  sqlite3 "$DB" "UPDATE session SET model='$NEWJSON' WHERE model IS NOT NULL;"
  echo "db: $(sqlite3 "$DB" "SELECT count(*) FROM session WHERE model='$NEWJSON';") sessions flipped"
  OPENCODE_SERVER_PASSWORD="$PW" nohup opencode serve --port 4096 >> /tmp/oc-serve.log 2>&1 &
  for i in $(seq 1 20); do
    CODE="$(curl -s -o /dev/null -w '%{http_code}' -u "opencode:$PW" http://127.0.0.1:${PORT:-4096}/global/health 2>/dev/null || echo 000)"
    [ "$CODE" = "200" ] && break
    sleep 1
  done
  NOAUTH="$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:4096/session 2>/dev/null || echo 000)"
  if [ "$NOAUTH" != "401" ]; then
    echo "WARNING: auth not enforced (noauth=$NOAUTH) — run: nohup bash ~/.config/opencode/bin/oc-flip-auth.sh &"
  fi
fi

echo
echo "switched to $MODEL (variant: $VARIANT)"
echo "next: re-run oc-rig.sh so the lanes restart on it. In-flight turns keep the old model."
