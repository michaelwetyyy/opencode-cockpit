# Agent-driven setup

The fastest way to install the harness: **paste the prompt below into an
opencode session** on the target machine and let the agent do the work.
It assumes macOS or Linux with the `opencode` CLI already installed and
authenticated.

---

```text
Set up the opencode-cockpit fleet harness on this machine.

1. Clone the repo and install the scripts:
   git clone https://github.com/michaelwetyyy/opencode-cockpit.git /tmp/oc-cockpit
   mkdir -p ~/.config/opencode/bin
   cp /tmp/oc-cockpit/bin/* ~/.config/opencode/bin/
   chmod +x ~/.config/opencode/bin/*

2. Ensure the backend is running on port 4096:
   curl -sf http://127.0.0.1:4096/global/health || \
     nohup opencode serve --port 4096 >>/tmp/oc-serve.log 2>&1 &

3. Create the lane sessions (idempotent):
   bash ~/.config/opencode/bin/lane-sessions.sh

4. Start the notification daemon:
   nohup python3 ~/.config/opencode/bin/oc-notify.py watch \
     >>/tmp/oc-notify-watch.log 2>&1 &

5. Optional — build the tmux rig for a live dashboard:
   bash ~/.config/opencode/bin/oc-rig.sh

6. Verify everything:
   python3 ~/.config/opencode/bin/oc-fleet status
   python3 ~/.config/opencode/bin/oc-nudge.py        # dry run, expect "no exhausted sessions"

Report each step's result honestly as you go. Do not modify script contents.
If any step fails, stop and report the exact error instead of improvising.
```

---

## What the agent will have built

| Piece | Where |
|---|---|
| 19 fleet scripts | `~/.config/opencode/bin/` |
| Lane sessions (`work`, `homelab`, `personal`, `control`, `hands-off`) | opencode server |
| Completion-routing daemon | `oc-notify.py watch` (background) |
| Live board | `oc-fleet status` or the tmux rig |

## Manual alternative

Every step above is a plain shell command — run them yourself if you prefer.
Lane names are constants near the top of each script; rename them to match
your own workspace vocabulary.
