# Rig Control — Command Reference

Every operator-facing tool for the cockpit, one line each. All scripts live
in `~/.config/opencode/bin/`. Server: `:4096`, auth = `opencode:<.serve-auth>`.

## Rig & fleet lifecycle

| Command | What it does |
|---|---|
| `oc-rig.sh` | Build + attach the 3×2 tmux rig (5 lanes + hub). Re-run anytime; warns about in-flight turns it will interrupt |
| `oc-rig-stop.sh` | Full shutdown: rig session, :4096 backend, all workers |
| `lane-sessions.sh` | (Re)create the 5 titled lane sessions — idempotent |
| `oc-model.sh` | Show current model/variant for the whole fleet |
| `oc-model.sh <provider/model> [variant]` | Switch EVERYTHING: config defaults, 36 agent frontmatters, and every live session (DB flip w/ backup + authed server restart). Idempotent |
| `oc-flip-auth.sh` | Restart :4096 with OPENCODE_SERVER_PASSWORD enforced (detached; verifies 401/200) |

## Status & observation

| Command | What it does |
|---|---|
| `oc-cockpit.py live` | Dashboard: orchestrators (+pool glyphs), worker graph, burn rate, ATTENTION footer |
| `oc-cockpit.py board` | Task board from live todo lists |
| `oc-tail.py <title\|ses_id>` | Live-stream any session's messages (works on headless pool slots too) |
| `oc-fleet` | One-shot fleet status + revival front door |
| `oc-check.py` | Health check helper |

## Nudging & recovery

| Command | What it does |
|---|---|
| `oc-nudge.py` | List sessions whose auto-restarts are exhausted (dry run) |
| `oc-nudge.py --send` | Manual revival nudge to ALL exhausted sessions (aborts zombie turns first, resets counters) |
| `oc-nudge.py --send <title\|id>` | Revive one specific session |
| `oc-nudge.sh <sid> "<text>"` | Send an arbitrary operator-authorized prompt into a session |

## Dispatch

| Command | What it does |
|---|---|
| `oc-dispatch-pool.sh <tensorhost\|homelab\|personal> <prompt...>` | Route a task to one idle capacity slot (-2/-3) of that workspace |
| `oc-dispatch.sh <sid> <prompt...>` | Fire a prompt at one specific session (records codex callback if applicable) |

## Hygiene

| Command | What it does |
|---|---|
| `oc-prune.py` | Dry-run: rotated-out workers (not worked in last 2 turns, todos closed) + strays over 30-session budget |
| `oc-prune.py --apply` | Actually delete them (operator-gated) |
| `oc-watchdog.py` | Watchdog daemon helper |

## Background daemons (normally always running)

| Process | Purpose | Logs |
|---|---|---|
| `opencode serve --port 4096` | The backend (auth enforced) | /tmp/oc-serve.log |
| `oc-notify.py watch` | Worker-completion routing to parents/codex; macOS ping ONLY when restarts are exhausted | /tmp/oc-notify-watch.log |
| `oc-kicker.py` | SSE listener → instant cockpit refresh on state change | (spawned by hub) |
| `oc-hub.sh` | Cockpit pane + backend/lane watchdog (runs inside rig) | — |

Restart daemons:
```
nohup python3 ~/.config/opencode/bin/oc-notify.py watch >> /tmp/oc-notify-watch.log 2>&1 &
nohup bash ~/.config/opencode/bin/oc-flip-auth.sh &   # if auth/backend needs re-enforcing
```

## Keys & tricks

- **Detach instead of closing**: `ctrl+b d` keeps everything running; closing kills in-flight turns (auto-resume handles it, but expect re-work)
- **Scroll cockpit**: mouse wheel or `ctrl+b [` (q resumes)
- **Hub keys**: `v` toggle view · `l` live · `b` board · `a` active-only · `q` quit
- **After laptop-close/rig-restart**: run `python3 ~/.config/opencode/bin/oc-cockpit.py live` once (fires detection), then `oc-nudge.py --send` if anything is STUCK
- **Auth**: everything reads `~/.config/opencode/.serve-auth`; raw API calls need `-u "opencode:$(cat ~/.config/opencode/.serve-auth)"`

Full reconstruction guide (fresh machine): see RECONSTRUCTION.md in the export bundle.
