#!/usr/bin/env python3
"""oc-kicker: SSE listener that touches .cockpit-trigger on fleet state
transitions so the cockpit hub can refresh instantly instead of waiting
out its 10s tick. Debounced — at most one touch per KICK_DEBOUNCE secs.

Trigger events (state transitions, NOT token deltas):
  - an assistant message completes
  - session created/deleted/updated status flips
"""
import json
import os
import sys
import time
import urllib.request

PORT = sys.argv[1] if len(sys.argv) > 1 else "4096"
BASE = f"http://127.0.0.1:{PORT}"
HOME = os.path.expanduser("~")
TRIGGER_F = f"{HOME}/.config/opencode/.cockpit-trigger"
KICK_DEBOUNCE = 2.0


def auth_headers():
    pw = os.environ.get("OPENCODE_SERVER_PASSWORD")
    if not pw:
        try:
            pw = open(f"{HOME}/.config/opencode/.serve-auth").read().strip()
        except Exception:
            pw = ""
    if not pw:
        return {}
    import base64
    return {"Authorization": "Basic " +
            base64.b64encode(f"opencode:{pw}".encode()).decode()}


def interesting(payload):
    try:
        evt = json.loads(payload)
    except Exception:
        return False
    if not isinstance(evt, dict):
        return False
    t = evt.get("type", "")
    if t.startswith("session.") or t.startswith("todo."):
        return True
    if t.startswith("message."):
        props = evt.get("properties") or {}
        info = props.get("info") if isinstance(props, dict) else None
        if isinstance(info, dict) and info.get("role") == "assistant":
            return bool((info.get("time") or {}).get("completed"))
        return False
    return False


def main():
    open(TRIGGER_F, "a").close()
    last_touch = 0.0
    while True:
        data_buf = []
        try:
            req = urllib.request.Request(BASE + "/event", headers=auth_headers())
            stream = urllib.request.urlopen(req, timeout=None)
        except Exception:
            time.sleep(5)
            continue
        try:
            while True:
                raw = stream.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    data_buf.append(line[5:].strip() if line.startswith("data:") else "")
                    continue
                payload = "\n".join(d for d in data_buf if d)
                data_buf = []
                if not payload or not interesting(payload):
                    continue
                now = time.monotonic()
                if now - last_touch >= KICK_DEBOUNCE:
                    last_touch = now
                    with open(TRIGGER_F, "w") as f:
                        f.write(str(time.time()))
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass


if __name__ == "__main__":
    main()
