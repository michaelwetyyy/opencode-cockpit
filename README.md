# opencode-cockpit

A self-monitoring cockpit and revival harness for [opencode](https://opencode.ai) agent fleets.

Run many opencode sessions as a managed fleet — lanes, workers, subagents — with a live tmux dashboard, push-based completion routing, automatic detection of dead/stalled agents, and one-command revival.

![status](https://img.shields.io/badge/status-battle--tested-green)

## The problem it solves

Long-running agent fleets die quietly: a model returns an empty generation, an orchestrator wedges mid-turn, a worker takes a dispatch and produces nothing. Without supervision you discover the corpses hours later. This harness makes death **loud** and recovery **cheap**:

- **Silent-death detection** — finished turns with zero output tokens are flagged, not mistaken for success
- **Spinner-truth states** — `● WORKING`, `● THINKING` (server-busy-gated), `◌ interrupted`, corpse detection via `/session/status`
- **Hard-interrupt + fast-retry** — aborted corpses never clog queues; provider dead-windows get punched with 60s retry bursts that spare the escalation budget
- **Push-based delegation feedback** — worker completions route to their owning orchestrator session (`parentID` routing), so routers wake exactly when their workers finish
- **Escalation ladder** — revive → dedup → hard restart → honest `STUCK (needs operator)`

## Components

| Script | Role |
|---|---|
| `oc-cockpit.py` | Live board: orchestrators, worker graph, progress bars, sparklines, burn rate, ATTENTION footer |
| `oc-rig.sh` / `oc-hub.sh` | 3×2 tmux rig with bonded hub pane + backend/lane watchdog |
| `oc-notify.py watch` | Daemon routing worker terminal states to owning orchestrators + macOS toasts |
| `oc-nudge.py` | Revival tool: aborts zombie turns, resets counters, re-nudges (all or one) |
| `oc-fleet` | Front door: status / check / renudge / nudge |
| `oc-check.py` | Read-only JSON snapshot of any session |
| `oc-tail.py` | Live-stream any session's messages |
| `lane-sessions.sh` | Idempotently create the lane sessions |
| `oc-dispatch.sh` / `oc-dispatch-pool.sh` | Fire prompts at specific sessions or idle pool slots |
| `oc-prune.py` | Rotated-out worker hygiene (dry-run by default) |
| `oc-watchdog.py`, `oc-kicker.py`, `oc-model.sh`, `oc-flip-auth.sh` | Support cast |

**Setup**: paste the prompt from [AGENT_SETUP.md](AGENT_SETUP.md) into an opencode session — or follow the manual steps there.

See [COMMANDS.md](COMMANDS.md) for the full command reference.

## Setup

**Seamless (agent-driven):** open an opencode session on the target machine and paste [AGENT_SETUP.md](AGENT_SETUP.md) — your agent installs, configures and verifies everything.

## Quick start

```bash
# prerequisites: opencode CLI, python3, tmux; server auth via OPENCODE_SERVER_PASSWORD
opencode serve --port 4096 &
./bin/lane-sessions.sh            # create lane sessions
./bin/oc-rig.sh                   # attach the tmux rig
nohup python3 bin/oc-notify.py watch >> /tmp/oc-notify-watch.log 2>&1 &

python3 bin/oc-cockpit.py live    # the board
```

Lane names default to `work` / `homelab` / `personal` — they're constants near the top of each script; rename to taste.

## Design notes

- **REST over SSE**: polling is primary because event streams can silently die; the board tells the truth about corpses within seconds.
- **Token truth**: output-token counts distinguish "finished" from "did anything" — empty generations are deaths, not successes.
- **Bounded autonomy**: nudges escalate honestly to `STUCK (needs operator)` instead of looping forever; destructive actions stay operator-gated.
- **Durable state beats session memory**: every daemon persists watermarks/counters to disk so restarts never lose position.

## Status

Extracted from a production fleet that has run daily multi-hour workloads across ~40 agents. Battle scars included.

## Project credit

Project contact: [Michael Wettasinghe](https://michael.tensorhost.com/).

## License

MIT — see [LICENSE](LICENSE).
