#!/usr/bin/env python3
"""oc-tail: live message tailer for any opencode session (title or id).

usage: oc-tail.py <title|session-id> [port]

Polls the :4096 server (Basic auth from .serve-auth) every 2s and prints
new user/assistant messages as they land. Ctrl-C to stop.
"""
import base64
import json
import os
import sys
import time
import urllib.request

PORT = sys.argv[2] if len(sys.argv) > 2 else "4096"
BASE = f"http://127.0.0.1:{PORT}"
PW = open(os.path.expanduser("~/.config/opencode/.serve-auth")).read().strip()
TOKEN = base64.b64encode(f"opencode:{PW}".encode()).decode()
HDR = {"Authorization": f"Basic {TOKEN}"}


def get(path):
    req = urllib.request.Request(BASE + path, headers=HDR)
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read().decode())


def resolve(target):
    if target.startswith("ses_"):
        return target, target
    for s in get("/session"):
        if s.get("title") == target:
            return s["id"], target
    raise SystemExit(f"no session titled {target!r}")


def main():
    sid, label = resolve(sys.argv[1])
    seen = set()
    print(f"── oc-tail: {label} ({sid}) ──", flush=True)
    # seed with existing messages silently
    try:
        for m in get(f"/session/{sid}/message"):
            seen.add(m["info"]["id"])
    except Exception:
        pass
    while True:
        try:
            for m in reversed(get(f"/session/{sid}/message")):
                mi = m.get("info", {})
                mid = mi.get("id")
                if not mid or mid in seen:
                    continue
                role = mi.get("role", "?")
                agent = mi.get("agent") or ""
                txt = ""
                for p in m.get("parts", []):
                    if p.get("type") == "text" and p.get("text"):
                        txt = p["text"]
                        break
                ts = time.strftime("%H:%M:%S", time.localtime(((mi.get("time") or {}).get("created") or time.time() * 1000) / 1000))
                tag = f"[{agent}]" if agent else ""
                body = txt.replace("\n", " ⏎ ")[:400] or "(tool-only turn)"
                print(f"{ts} {role:<9}{tag:<18} {body}", flush=True)
                seen.add(mid)
        except Exception:
            pass
        time.sleep(2)


if __name__ == "__main__":
    main()
