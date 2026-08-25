#!/usr/bin/env python3
"""oc-prune: keep the worker graph decluttered.

usage: oc-prune.py [--apply] [--turns N] [--budget N] [--include-workers]

Generation-based, NOT time-based. A worker is clutter only once the
dashboard has rotated past it:

  1. Rotated-out workers — ephemeral sessions (have parentID) that have NOT
     worked during their orchestrator's last --turns turns (default 2) AND
     have no open todos.
  2. Unnamed strays — titleless "New session - *" sessions are fair game
     only while total session count exceeds --budget (default 30); oldest
     first, just enough to get back under budget.

Protected:
  - standing lane sessions
  - persistent workers listed in ~/.config/opencode/sessions.md
    (pass --include-workers after rotating a ledger row)

--apply performs DELETE /session/<id> — destructive; run it only after the
operator has seen the dry-run output.
"""
import json
import os
import re
import sys
import urllib.request

PORT = 4096
BASE = f"http://127.0.0.1:{PORT}"
AUTH_F = os.path.expanduser("~/.config/opencode/.serve-auth")
try:
    _PW = open(AUTH_F).read().strip()
except Exception:
    _PW = ""
import base64 as _b64
_AUTH_H = {"Authorization": "Basic " + _b64.b64encode(f"opencode:{_PW}".encode()).decode()} if _PW else {}

HOME = os.path.expanduser("~")
LEDGER = f"{HOME}/.config/opencode/sessions.md"
LANE_TITLES = {"control", "work", "work-board", "homelab", "personal", "hands-off"}
TURNS = 2
BUDGET = 30
TURN_NOISE_PREFIXES = ("COCKPIT RESUME NUDGE", "FLEET NOTICE")


def get(path):
    try:
        with urllib.request.urlopen(urllib.request.Request(BASE + path, headers=_AUTH_H), timeout=5) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        print(f"ERROR: {e}")
        sys.exit(1)


def ledger_ids():
    out = set()
    try:
        txt = open(LEDGER).read()
        out.update(re.findall(r"ses_[A-Za-z0-9]+", txt))
    except Exception:
        pass
    return out


def sess_updated(s):
    t = s.get("time") or {}
    return t.get("updated") or t.get("created") or 0


def turn_window_start(sid, turns=TURNS):
    """Epoch-ms when the parent's previous turn began (2nd-to-last real user
    message). 0 when fewer than `turns` turns exist (nothing rotates out)."""
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{BASE}/session/{sid}/message", headers=_AUTH_H), timeout=10) as r:
            msgs = json.loads(r.read().decode())
    except Exception:
        return 0
    bounds = []
    for m in reversed(msgs):
        mi = m.get("info", {})
        if mi.get("role") != "user":
            continue
        txt = ""
        for p in m.get("parts", []):
            if p.get("type") == "text":
                txt = p.get("text") or ""
                break
        if any(txt.startswith(pfx) for pfx in TURN_NOISE_PREFIXES):
            continue
        created = (mi.get("time") or {}).get("created") or 0
        if created:
            bounds.append(created)
        if len(bounds) >= turns:
            break
    if len(bounds) < turns:
        return 0
    return bounds[turns - 1]


def has_open_todos(sid):
    for it in get(f"/session/{sid}/todo") or []:
        if it.get("completed") is not True and str(it.get("status", "")).lower() != "completed":
            return True
    return False


def main():
    args = sys.argv[1:]
    apply = "--apply" in args
    include_workers = "--include-workers" in args
    turns = int(args[args.index("--turns") + 1]) if "--turns" in args else TURNS
    budget = int(args[args.index("--budget") + 1]) if "--budget" in args else BUDGET

    sessions = get("/session")
    by_title = {}
    lane_ids = set()
    children_of = {}
    for s in sessions:
        by_title.setdefault(s.get("title"), s)
    for t in LANE_TITLES:
        if t in by_title:
            lane_ids.add(by_title[t]["id"])
    for s in sessions:
        p = s.get("parentID")
        if p:
            children_of.setdefault(p, []).append(s)
    ledger = ledger_ids()
    by_id = {s["id"]: s for s in sessions}

    window_cache = {}

    def in_window(parent_id, sid):
        if parent_id not in window_cache:
            window_cache[parent_id] = turn_window_start(parent_id, turns)
        cutoff = window_cache[parent_id]
        if not cutoff:
            return True  # lane has fewer than `turns` turns: keep everything
        s = by_id.get(sid)
        return bool(s) and sess_updated(s) >= cutoff

    keep_sets = {}
    cands = []
    seen = set()

    # 1. rotated-out ephemeral workers
    for lane_id in lane_ids:
        kids = children_of.get(lane_id, [])
        keep_sets[lane_id] = {s["id"] for s in kids if in_window(lane_id, s["id"])}
        for s in kids:
            sid = s["id"]
            if sid in keep_sets[lane_id] or sid in seen or sid in ledger:
                continue
            if has_open_todos(sid):
                continue
            seen.add(sid)
            cands.append((sid, (s.get("title") or "")[:48], "rotated out of dashboard"))

    # also sweep workers parented to other primaries (e.g. hands-off auto)
    for pid, kids in children_of.items():
        if pid in lane_ids or not kids:
            continue
        parent = by_id.get(pid) or {}
        if parent.get("title") in LANE_TITLES:
            continue
        keep = {s["id"] for s in kids if in_window(pid, s["id"])}
        for s in kids:
            sid = s["id"]
            if sid in keep or sid in seen or sid in ledger:
                continue
            if has_open_todos(sid):
                continue
            seen.add(sid)
            cands.append((sid, (s.get("title") or "")[:48], "rotated out of dashboard"))

    if include_workers:
        protected_newest = set().union(*keep_sets.values()) if keep_sets else set()
        for sid in list(ledger):
            s = by_id.get(sid)
            if not s or sid in protected_newest or sid in seen:
                continue
            if has_open_todos(sid):
                continue
            seen.add(sid)
            cands.append((sid, (s.get("title") or "")[:48], "ledger worker (--include-workers)"))

    # 2. unnamed strays over budget
    over = len(sessions) - budget
    if over > 0:
        strays = sorted(
            (s for s in sessions if (s.get("title") or "").startswith("New session - ") and s["id"] not in seen),
            key=sess_updated,
        )
        for s in strays[:over]:
            cands.append((s["id"], (s.get("title") or "")[:48], f"stray over budget ({len(sessions)}>{budget})"))

    if not cands:
        print("nothing to prune — graph is clean")
        return
    print(f"{len(sessions)} sessions · window: workers active in last {turns} turn(s) · budget {budget}")
    print(f"{'SESSION':<28}  REASON / TITLE")
    for sid, title, reason in cands:
        print(f"{sid:<28}  [{reason}] {title}")
    if not apply:
        print(f"\ndry-run: {len(cands)} candidate(s). Review, then run with --apply to delete.")
        return
    ok = fail = 0
    for sid, *_rest in cands:
        req = urllib.request.Request(f"{BASE}/session/{sid}", method="DELETE", headers=_AUTH_H)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                ok += r.status == 200
        except Exception:
            fail += 1
    print(f"applied: deleted {ok}, failed {fail}. If any were ledger rows, update sessions.md.")


if __name__ == "__main__":
    main()
