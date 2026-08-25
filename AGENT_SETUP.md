# Agent setup

Open an opencode session on the target machine and paste the block below.
The agent performs the full install and verifies it. No manual steps.

---

Set up the opencode-cockpit fleet harness on this machine:

1. Prerequisites: verify `opencode`, `python3` and `tmux` are installed (`command -v`). Report any that are missing and stop.
2. Install scripts: `mkdir -p ~/.config/opencode/bin && cp <this-repo>/bin/* ~/.config/opencode/bin/ && chmod +x ~/.config/opencode/bin/*`
3. Backend: if `curl -s http://127.0.0.1:4096/global/health` fails, start one with `nohup opencode serve --port 4096 >>/tmp/oc-serve.log 2>&1 &` and wait for health to pass.
4. Lanes: run `bash ~/.config/opencode/bin/lane-sessions.sh` (idempotent).
5. Notification daemon: `nohup python3 ~/.config/opencode/bin/oc-notify.py watch >> /tmp/oc-notify-watch.log 2>&1 &`
6. Verify: `python3 ~/.config/opencode/bin/oc-fleet status` must render a board; `python3 ~/.config/opencode/bin/oc-nudge.py` (dry-run) must exit cleanly.

Rules: do not modify script contents; report every step's result honestly; if a step fails, stop and show the exact error.
