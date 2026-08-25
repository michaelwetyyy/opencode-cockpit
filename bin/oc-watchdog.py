#!/usr/bin/env python3
"""oc-watchdog: enforces fleet invariants. Run periodically by oc-hub.

Invariants enforced:
  1. Exactly ONE pane per registry slot (kills duplicates).
  2. Tracked panes are alive; dead ones are revived with their exact cmd.
  3. Registry ids follow surviving panes when tmux rebuilds shift them.
  4. Escalation: a lane nudged >=2 times without recovery gets its pane
     hard-restarted (fresh TUI, same persistent session) at most hourly.
"""
import json
import os
import re
import subprocess
import time

HOME = os.path.expanduser("~")
REG = f"{HOME}/.config/opencode/.rig-panes.json"
STATE_F = f"{HOME}/.config/opencode/.cockpit-state.json"


def run(args, timeout=10):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None


def load_state():
    try:
        return json.load(open(STATE_F))
    except Exception:
        return {}


def save_state(st):
    try:
        json.dump(st, open(STATE_F, "w"))
    except Exception:
        pass


def norm(cmd):
    return re.sub(r"\s+", " ", (cmd or "").replace('"', "").strip())


def main():
    reg = json.load(open(REG))
    raw = run(["tmux", "list-panes", "-t", "rig", "-F", "#{pane_id}\t#{pane_dead}\t#{pane_start_command}"])
    if raw is None or not raw.stdout.strip():
        print("DOWN:no rig session")
        return
    panes = [line.split("\t", 2) for line in raw.stdout.strip().split("\n") if line]

    by_cmd = {}
    for pid, dead, scmd in panes:
        if "oc-hub.sh" in scmd:
            continue
        by_cmd.setdefault(norm(scmd), []).append((pid, dead))

    actions = []
    escalated_now = []
    st = load_state()
    now = time.time()
    esc = st.setdefault("__escalated", {})

    for slot, ent in reg.items():
        want = norm(ent["cmd"])
        cands = by_cmd.get(want, [])
        if not cands:
            continue

        tracked = next(((p, d) for p, d in cands if p == ent["id"]), None)

        # 1. Dead tracked pane -> revive in place.
        if tracked and tracked[1] == "1":
            run(["tmux", "respawn-pane", "-k", "-t", ent["id"], ent["cmd"]])
            actions.append(f"REVIVED:{slot}")
            continue

        # 2. Kill duplicates beyond one survivor.
        if tracked:
            keep = ent["id"]
        else:
            keep = cands[0][0]  # adopt a survivor as the new tracked pane
        for pid, _dead in cands:
            if pid != keep:
                run(["tmux", "kill-pane", "-t", pid])
                actions.append(f"DEDUPED:{slot} ({pid})")
        if keep != ent["id"]:
            ent["id"] = keep

        # 3. Escalation: repeatedly-nudged lane -> hard restart its pane.
        m = re.search(r"(ses_[A-Za-z0-9]+)", ent["cmd"])
        if m:
            sid = m.group(1)
            rec = st.get(sid) or {}
            if rec.get("count", 0) >= 2:
                last_esc = esc.get(sid, 0)
                if now - last_esc > 3600:
                    run(["tmux", "respawn-pane", "-k", "-t", ent["id"], ent["cmd"]])
                    esc[sid] = now
                    actions.append(f"HARD-RESTART:{slot}")
                    st[sid] = {"count": 0, "ts": now}  # fresh episode after restart

    save_state(st)
    for a in actions:
        print(a)


if __name__ == "__main__":
    main()
