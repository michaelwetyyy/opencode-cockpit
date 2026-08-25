#!/usr/bin/env bash
# oc-rig-stop: full fleet shutdown — kills the rig session (all lane panes),
# the :4096 backend, and therefore every API-driven worker generation.
set -u
tmux kill-session -t rig 2>/dev/null && echo "rig session closed"
sleep 0.5
if pkill -f 'opencode serve --port 4096' 2>/dev/null; then
  echo "backend stopped"
else
  echo "backend already down"
fi
rm -f "$HOME/.config/opencode/.cockpit-state.json" 2>/dev/null
echo "fleet stopped."
