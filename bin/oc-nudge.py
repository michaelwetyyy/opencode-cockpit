#!/usr/bin/env python3
"""oc-nudge: manually re-nudge sessions the cockpit has written off as
"nudges exhausted".

usage:
  oc-nudge.py            dry-run: list exhausted sessions
  oc-nudge.py --send     reset their nudge counters and re-send resume nudges
  oc-nudge.py --send <title|ses_id>   force a manual nudge to one session
"""
import base64
import json
import os
import sys
import time
import urllib.parse
import urllib.request

PORT = 4096
BASE = f"http://127.0.0.1:{PORT}"
HOME = os.path.expanduser("~")
STATE_F = f"{HOME}/.config/opencode/.cockpit-state.json"
NUDGE_MAX = 3


def auth_headers():
    pw = os.environ.get("OPENCODE_SERVER_PASSWORD")
    if not pw:
        try:
            pw = open(f"{HOME}/.config/opencode/.serve-auth").read().strip()
        except Exception:
            pw = ""
    if not pw:
        return {}
    return {"Authorization": "Basic " + base64.b64encode(f"opencode:{pw}".encode()).decode()}


def get(path):
    req = urllib.request.Request(BASE + path, headers=auth_headers())
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read().decode())


def post_async(sid, text):
    body = json.dumps({"parts": [{"type": "text", "text": text}]}).encode()
    req = urllib.request.Request(
        f"{BASE}/session/{urllib.parse.quote(str(sid), safe='')}/prompt_async",
        data=body,
        headers={"Content-Type": "application/json", **auth_headers()},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status == 204
    except Exception as e:
        print(f"  ! dispatch failed for {sid}: {e}")
        return False


def abort_session(sid):
    req = urllib.request.Request(f"{BASE}/session/{urllib.parse.quote(str(sid), safe='')}/abort",
                                 headers=auth_headers(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status == 200
    except Exception:
        return False


def clear_zombie(sid):
    """If the session is wedged (busy but no message progress >5min),
    abort the dead turn so the nudge can actually land."""
    try:
        statuses = get("/session/status") or {}
    except Exception:
        return False
    if (statuses.get(sid) or {}).get("type") != "busy":
        return False
    msgs = get(f"/session/{sid}/message")
    t = (msgs[-1].get("info", {}) or {}).get("time") or {} if msgs else {}
    upd = t.get("updated") or t.get("created") or 0
    import time as _t
    if upd and (_t.time() * 1000 - upd) / 1000 > 300:
        return abort_session(sid)
    return False


def load_state():
    try:
        return json.load(open(STATE_F))
    except Exception:
        return {}


def save_state(st):
    json.dump(st, open(STATE_F, "w"))


def main():
    args = [a for a in sys.argv[1:] if a != "--send"]
    do_send = "--send" in sys.argv
    st = load_state()

    if args:  # force-nudge one specific session
        target = args[0]
        sid = None
        label = target
        if not target.startswith("ses_"):
            hits = [s for s in get("/session")
                    if s.get("title") == target]
            if not hits:  # unique-prefix fallback (titles get truncated)
                hits = [s for s in get("/session")
                        if (s.get("title") or "").startswith(target)]
            if len(hits) == 1:
                sid, label = hits[0]["id"], hits[0]["title"]
        else:
            sid = target
        if sid is None:
            print(f"NOTFOUND (no unique title match): {target}")
            return
        if clear_zombie(sid):
            print(f"  zombie turn aborted -> {label}")
            time.sleep(1)
        ok = post_async(sid,
            "OPERATOR MANUAL NUDGE — resume immediately: finish remaining "
            "todos / answer the pending message. If genuinely blocked, reply "
            "stating the exact blocker.")
        if ok:
            st[sid] = {"count": 0, "ts": time.time()}
            save_state(st)
        print(("sent" if ok else "FAILED"), "->", label)
        return

    sessions = {s["id"]: s for s in get("/session")}
    exhausted = []
    for sid, rec in (st or {}).items():
        if not isinstance(rec, dict) or rec.get("count", 0) < NUDGE_MAX:
            continue
        if sid.startswith("__"):
            continue
        s = sessions.get(sid)
        if not s:
            continue
        exhausted.append((sid, (s.get("title") or "(untitled)")[:40], rec.get("count")))

    if not exhausted:
        print("no exhausted sessions — nothing to re-nudge")
        return
    for sid, title, cnt in sorted(exhausted, key=lambda x: x[1]):
        print(f"{sid}  [{cnt}/{NUDGE_MAX}]  {title}")
    if not do_send:
        print(f"\ndry-run: {len(exhausted)} session(s). Run with --send to re-nudge all of them.")
        return
    now = time.time()
    ok_n = fail_n = 0
    for sid, title, _cnt in exhausted:
        if clear_zombie(sid):
            print(f"  zombie turn aborted -> {title}")
            time.sleep(1)
        if post_async(sid,
            f"OPERATOR MANUAL NUDGE ({NUDGE_MAX + 1}th attempt) — you were "
            "written off as stuck after repeated automatic restarts. The "
            "operator is manually re-triggering you. Reconcile your durable "
            "records and resume immediately. If you are truly blocked, reply "
            "with the exact blocker and stop attempting silent retries."):
            st[sid] = {"count": 0, "ts": now}
            ok_n += 1
        else:
            fail_n += 1
    save_state(st)
    print(f"\nsent {ok_n}, failed {fail_n}. Counters reset — the cockpit will "
          "resume auto-nudging these on future stalls.")


if __name__ == "__main__":
    main()
