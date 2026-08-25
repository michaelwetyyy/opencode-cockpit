#!/usr/bin/env python3
"""oc-notify: push-based completion wait for opencode worker sessions.

usage:
  oc-notify.py await <session-id> [timeout-secs]   wait for ONE session
  oc-notify.py watch                               daemon: route every WORKER
                                                   terminal state to its owner

`await` performs authenticated, local REST checks and returns as soon as a NEW
completed assistant message lands in <session-id>. These checks consume no
model tokens. The server's SSE stream is retained only as a best-effort bonus
for the long-running watcher because current builds do not reliably emit it.
Prints: DONE <snippet>  |  TIMEOUT  |  ERROR <why>

`watch` runs forever. It watches every child worker and any top-level session
with a registered direct-Codex callback. It:
  * COMPLETED assistant message -> macOS toast plus exactly one wake-up:
      - direct Codex dispatch: after its exact ownership scope is released,
        `codex queue` into the originating task and consume the callback;
      - OpenCode dispatch: prompt_async into the owning parent session.
  * ABORTED/SILENT (assistant message without completion, stale) ->
    one "WORKER STALLED" notice to the owner.
  * UNRESPONSIVE (user dispatch unanswered too long) -> one notice to owner.
Dedupes across restarts via ~/.config/opencode/.oc-notify-state.json using a
completion-timestamp watermark, so messages landing while the daemon was down
are still delivered on next boot (nothing silently swallowed).
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request

PORT = 4096
BASE = f"http://127.0.0.1:{PORT}"
STATE_F = os.path.expanduser("~/.config/opencode/.oc-notify-state.json")
CALLBACK_F = os.path.expanduser("~/.config/opencode/.oc-codex-callbacks.json")
OWNERSHIP_BIN = os.path.expanduser("~/.config/opencode/bin/oc-ownership.py")
PROVIDER = "opencode"
MODEL = "x-preview-f-free"
STALE_SECS = 300        # assistant msg without completion -> stalled (matches cockpit INFLIGHT_HUNG_SECS)
UNRESPONSIVE_SECS = 600 # dispatch with no reply -> unresponsive
SWEEP_SECS = 20
MIN_PUSH_GAP = 15       # min seconds between pushes to the same parent
COCKPIT_STATE_F = os.path.expanduser("~/.config/opencode/.cockpit-state.json")
NUDGE_MAX = 3           # cockpit writes count>=this when restarts are exhausted


def auth_headers():
    try:
        pw = open(os.path.expanduser(
            "~/.config/opencode/.serve-auth")).read().strip()
    except Exception:
        return {}
    if not pw:
        return {}
    import base64
    tok = base64.b64encode(f"opencode:{pw}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def get(path):
    try:
        req = urllib.request.Request(BASE + path, headers=auth_headers())
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read().decode())
    except Exception:
        return None


def post(path, body, timeout=15):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **auth_headers()},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status
    except Exception:
        return None


def load_state():
    try:
        st = json.load(open(STATE_F))
        if isinstance(st, dict) and st.get("v") == 3:
            sessions = st.get("session_watermarks", {})
            return {"seen": set(st.get("seen", [])),
                    "wm": int(st.get("watermark_ms", 0)),
                    "sessions": sessions if isinstance(sessions, dict) else {}}
        if isinstance(st, dict) and st.get("v") == 2:
            return {"seen": set(st.get("seen", [])),
                    "wm": int(st.get("watermark_ms", 0)),
                    "sessions": {}}
        if isinstance(st, list):  # v1 format: bare id list, no watermark
            # cannot know what was already delivered -> treat ALL history as
            # seen and start the watermark at now (no downtime replay).
            return {"seen": set(st), "wm": int(time.time() * 1000),
                    "sessions": {}}
    except Exception:
        pass
    return {"seen": set(), "wm": 0, "sessions": {}}


def save_state(state):
    try:
        json.dump({"v": 3,
                   "seen": sorted(state["seen"])[-2000:],
                   "watermark_ms": state["wm"],
                   "session_watermarks": state["sessions"]},
                  open(STATE_F, "w"))
    except Exception:
        pass


def load_callbacks():
    try:
        callbacks = json.load(open(CALLBACK_F))
        return callbacks if isinstance(callbacks, dict) else {}
    except Exception:
        return {}


def save_callbacks(callbacks):
    try:
        import tempfile
        os.makedirs(os.path.dirname(CALLBACK_F), exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".oc-callbacks-",
                                   dir=os.path.dirname(CALLBACK_F))
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(callbacks, f, sort_keys=True)
            os.replace(tmp, CALLBACK_F)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
    except Exception:
        pass


def callback_scope_released(callback):
    """A direct Codex callback is final only after its exact scope is released."""
    required = ("scope", "owner", "agent", "session")
    if not all(callback.get(key) for key in required):
        return True  # legacy callbacks have no ownership envelope
    try:
        proc = subprocess.run(
            [OWNERSHIP_BIN, "check", "--scope", callback["scope"]],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if proc.returncode == 1:
            return True
        if proc.returncode != 0:
            return False
        payload = json.loads(proc.stdout)
        claim = payload.get("claim") or {}
    except Exception:
        return False
    same_dispatch = all(claim.get(key) == callback.get(key)
                        for key in ("owner", "agent", "session"))
    return not same_dispatch


def queue_codex(thread_id, text):
    """Queue one state-changing return into an idle Codex Desktop task."""
    if not thread_id:
        return False
    codex_bin = shutil.which("codex")
    if not codex_bin:
        for candidate in ("/usr/local/bin/codex",
                          "/opt/homebrew/bin/codex"):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                codex_bin = candidate
                break
    if not codex_bin:
        return False
    try:
        proc = subprocess.run(
            [codex_bin, "queue", "--thread", thread_id, "--message", text],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=15, check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False


def mac_notify(title, body):
    t = (title or "agent finished").replace("`", "'").replace("$", "").replace('"', "'")[:60]
    b = (body or "").replace("`", "'").replace("$", "").replace("\\", "").replace('"', "'")[:180]
    script = 'display notification "{}" with title "{}" sound name "Glass"'.format(b, t)
    os.system("osascript -e " + json.dumps(script))


def snippet_of(msg):
    for p in msg.get("parts", []):
        if p.get("type") == "text" and p.get("text"):
            return p["text"].strip().replace("\n", " ")[:160]
    return ""


def completed_assistant_msgs(sid):
    out = []
    for m in get(f"/session/{sid}/message") or []:
        mi = m.get("info", {})
        if mi.get("role") != "assistant":
            continue
        if not ((mi.get("time") or {}).get("completed") or mi.get("completed")):
            continue
        out.append((mi.get("id"), m))
    return out


def push_parent(parent_id, text):
    """Wake the owning orchestrator with a system-style note."""
    return post(f"/session/{parent_id}/message",
                {"providerID": PROVIDER, "modelID": MODEL,
                 "parts": [{"type": "text", "text": text}]}) is not None


def last_message(sid):
    msgs = get(f"/session/{sid}/message") or []
    if not msgs:
        return None, None
    m = msgs[-1]
    mi = m.get("info", {})
    ts = ((mi.get("time") or {}).get("created")
          or (mi.get("time") or {}).get("completed") or 0)
    return mi, ts


class Watch:
    def __init__(self):
        self.state = load_state()
        self.lock = threading.Lock()
        self.sessions = {}
        self.last_push = {}      # parent_id -> monotonic ts of last push
        self.stuck_notified = set()   # sids already mac-notified as exhausted
        self._last_stuck_check = 0.0

    def allow_push(self, parent):
        now = time.monotonic()
        if now - self.last_push.get(parent, 0) < MIN_PUSH_GAP:
            return False
        self.last_push[parent] = now
        return True

    def deliver(self, sess, title, snippet, kind, message_info=None):
        """Route deliveries. macOS notifications are reserved for
        needs-user-attention events (see check_stuck); DONE/STALLED/
        UNRESPONSIVE are handled by parent wake + codex callbacks only."""
        sid = sess.get("id")
        callbacks = load_callbacks()
        callback = callbacks.get(sid) if sid else None
        if kind == "DONE" and isinstance(callback, dict):
            completed_ms = int((((message_info or {}).get("time") or {})
                                .get("completed")) or 0)
            registered_ms = int(callback.get("registered_at_ms") or 0)
            if not completed_ms or completed_ms < registered_ms:
                return
            if not callback_scope_released(callback):
                return
            thread_id = callback.get("thread_id")
            line = (f"[OpenCode completion nudge] {title} finished: {snippet}. "
                    "Read only the returned final and durable claim, then "
                    "continue the exact workflow. Do not poll the worker.")
            if queue_codex(thread_id, line):
                callbacks.pop(sid, None)
                save_callbacks(callbacks)
                return
        parent = sess.get("parentID")
        if not parent:
            return
        if not self.allow_push(parent):
            return
        line = {"DONE": f"[oc-notify] WORKER DONE — {title}: {snippet}",
                "STALLED": f"[oc-notify] WORKER STALLED (no completion for "
                           f"{STALE_SECS}s+, likely aborted) — {title}. "
                           f"Investigate or redispatch.",
                "UNRESPONSIVE": f"[oc-notify] WORKER UNRESPONSIVE — {title} "
                                f"took your dispatch but produced nothing for "
                                f"{UNRESPONSIVE_SECS}s+. Check or reassign."}[kind]
        push_parent(parent, line)

    def handle_completed(self, sid, info):
        ts = int((info.get("time") or {}).get("completed") or 0)
        with self.lock:
            if (info.get("id") in self.state["seen"]
                    or ts <= int(self.state["sessions"].get(sid, 0))):
                return
            self.state["seen"].add(info.get("id"))
            self.state["wm"] = max(self.state["wm"], int(ts or 0))
            self.state["sessions"][sid] = ts
            save_state(self.state)
        sess = self.sessions.get(sid) or {}
        title = sess.get("title") or sid[:16]
        parts = None
        for m in get(f"/session/{sid}/message") or []:
            if m.get("info", {}).get("id") == info.get("id"):
                parts = m.get("parts", [])
                break
        snippet = snippet_of({"parts": parts or []}) or "(tool-only turn — no text output)"
        self.deliver(sess, title, snippet, "DONE", info)

    def seed(self):
        """Silently mark history older than the watermark; surface newer."""
        fresh = []
        callbacks = load_callbacks()
        statuses = get("/session/status") or {}
        for s in get("/session") or []:
            sid = s.get("id")
            if not sid or (not s.get("parentID") and sid not in callbacks):
                continue
            self.sessions[sid] = s
            callback = callbacks.get(sid) if isinstance(callbacks.get(sid), dict) else {}
            floor = max(int(self.state["sessions"].get(sid, 0)),
                        int(callback.get("registered_at_ms") or 0))
            if not floor:
                floor = self.state["wm"]
            pending = []
            for mid, m in completed_assistant_msgs(sid):
                mi = m.get("info", {})
                ts = int(((mi.get("time") or {}).get("completed")) or 0)
                if ts and ts > floor:
                    pending.append((ts, mid, m))
                else:
                    self.state["seen"].add(mid)
            if pending and (statuses.get(sid) or {}).get("type") != "busy":
                fresh.append((s, max(pending, key=lambda item: (item[0], item[1]))[2]))
        save_state(self.state)
        n = len(self.state["seen"])
        print(f"oc-notify watch: seeded {n} seen; {len(fresh)} missed during "
              f"downtime", flush=True)
        # WELCOME BACK: aggregate everything missed into ONE digest per
        # owning orchestrator instead of N separate pushes.
        by_parent = {}
        max_ts = self.state["wm"]
        for s, m in fresh:
            mi = m.get("info", {})
            with self.lock:
                self.state["seen"].add(mi.get("id"))
                ts = int(((mi.get("time") or {}).get("completed")) or 0)
                if ts > max_ts:
                    max_ts = ts
                self.state["sessions"][s["id"]] = max(
                    int(self.state["sessions"].get(s["id"], 0)), ts)
            title = s.get("title") or s["id"][:16]
            snippet = snippet_of(m) or "(no text)"
            if s.get("id") in callbacks:
                self.deliver(s, title, snippet, "DONE", m.get("info") or {})
                continue
            by_parent.setdefault(s.get("parentID"), []).append(
                f"- {title}: {snippet[:120]}")
        if fresh:
            self.state["wm"] = max_ts
            save_state(self.state)
        for parent, items in by_parent.items():
            if not parent:
                continue
            mac_notify("welcome back",
                       f"{len(items)} worker event(s) while you were away")
            push_parent(parent, "[oc-notify] WELCOME BACK — while you were "
                                "away:\n" + "\n".join(items[:10]))

    def sweep_once(self):
        """REST-poll pass. NOTE: the server's /event SSE stream currently
        broadcasts nothing (verified empirically), so polling is the primary
        delivery mechanism; the SSE loop stays as a bonus if that's fixed."""
        now_ms = time.time() * 1000
        callbacks = load_callbacks()
        statuses = get("/session/status") or {}
        for s in get("/session") or []:
            sid = s.get("id")
            if not sid or (not s.get("parentID") and sid not in callbacks):
                continue
            self.sessions[sid] = s
            # 1) new COMPLETED assistant messages -> DONE routing
            recent = ((s.get("time") or {}).get("updated") or 0) > now_ms - 600_000
            busy = (statuses.get(sid) or {}).get("type") == "busy"
            if recent and not busy:
                callback = callbacks.get(sid) if isinstance(callbacks.get(sid), dict) else {}
                floor = max(int(self.state["sessions"].get(sid, 0)),
                            int(callback.get("registered_at_ms") or 0))
                pending = []
                for mid, m in completed_assistant_msgs(sid):
                    mi = m.get("info", {})
                    ts = int(((mi.get("time") or {}).get("completed")) or 0)
                    if ts > floor:
                        pending.append((ts, mid, mi))
                if pending:
                    _, _, latest = max(pending, key=lambda item: (item[0], item[1]))
                    self.handle_completed(sid, latest)
            # 2) stalled / unresponsive detection
            mi2, ts = last_message(sid)
            if not mi2:
                continue
            mi, ts = mi2, ts
            guard = None
            kind = None
            age = (time.time() * 1000 - ts) / 1000 if ts else 0
            if mi.get("role") == "assistant":
                done = (mi.get("time") or {}).get("completed") or mi.get("completed")
                if not done and age > STALE_SECS:
                    kind, guard = "STALLED", f"{sid}:{mi.get('id')}:stall"
            elif mi.get("role") == "user":
                if age > UNRESPONSIVE_SECS:
                    kind, guard = "UNRESPONSIVE", f"{sid}:last-user:unresp"
            if not kind:
                continue
            with self.lock:
                if guard in self.state["seen"]:
                    continue
                self.state["seen"].add(guard)
                save_state(self.state)
            title = s.get("title") or sid[:16]
            self.deliver(s, title, snippet_of({"parts": []}) or "(no output)",
                         kind)

    def check_stuck(self):
        """macOS-notify ONLY when the cockpit has exhausted auto-restarts on a
        session — the single case that genuinely requires operator hands."""
        now = time.monotonic()
        if now - self._last_stuck_check < 10:
            return
        self._last_stuck_check = now
        try:
            cs = json.load(open(COCKPIT_STATE_F))
        except Exception:
            return
        titles = {}
        for sid, rec in cs.items():
            if not isinstance(rec, dict) or sid.startswith("__"):
                continue
            count = rec.get("count", 0)
            if count >= NUDGE_MAX:
                if sid in self.stuck_notified:
                    continue
                self.stuck_notified.add(sid)
                if not titles:
                    titles = {s["id"]: (s.get("title") or sid[:16])
                              for s in get("/session")}
                mac_notify("⚠ fleet needs you",
                           f"{titles.get(sid, sid[:16])}: auto-restarts "
                           f"exhausted — run oc-nudge.py")
            elif sid in self.stuck_notified:
                self.stuck_notified.discard(sid)  # recovered; re-arm

    def sweeper(self):
        while True:
            try:
                self.sweep_once()
                self.check_stuck()
            except Exception:
                pass
            time.sleep(SWEEP_SECS)


def run_await(sid, timeout):
    baseline = get(f"/session/{sid}/message") or []
    seen = {m.get("info", {}).get("id") for m in baseline}
    print(f"oc-notify: listening on {sid} (baseline {len(seen)} messages, timeout {int(timeout)}s)", flush=True)

    start = time.time()
    candidate = None
    idle_since = None
    while time.time() - start < timeout:
        for mid, m in reversed(completed_assistant_msgs(sid)):
            if mid in seen or mid is None:
                continue
            candidate = m
            break
        statuses = get("/session/status") or {}
        busy = (statuses.get(sid) or {}).get("type") == "busy"
        if busy:
            idle_since = None
        elif idle_since is None:
            idle_since = time.monotonic()
        if (candidate is not None and idle_since is not None
                and time.monotonic() - idle_since >= 5):
            print(f"DONE {snippet_of(candidate)}")
            sys.exit(0)
        time.sleep(2)
    print("TIMEOUT")
    sys.exit(1)


def run_watch():
    w = Watch()
    threading.Thread(target=w.sweeper, daemon=True).start()
    w.seed()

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
                if not payload:
                    continue
                try:
                    evt = json.loads(payload)
                except Exception:
                    continue
                info = evt.get("info") if isinstance(evt, dict) else None
                if not isinstance(info, dict) or info.get("role") != "assistant":
                    continue
                sid = info.get("sessionID")
                sess = w.sessions.get(sid)
                if sess is None:
                    fresh = {s["id"]: s for s in (get("/session") or [])}
                    if sid not in fresh:
                        continue
                    with w.lock:
                        w.sessions.update(fresh)
                    sess = w.sessions[sid]
                callbacks = load_callbacks()
                if not sess.get("parentID") and sid not in callbacks:
                    continue
                mid = info.get("id")
                if not mid:
                    continue
                if not ((info.get("time") or {}).get("completed") or info.get("completed")):
                    continue  # sweeper owns incomplete/stalled cases
                # A completed assistant message may be only a preamble before a
                # tool call. The authenticated REST sweeper delivers only after
                # the whole session is idle and selects the newest completion.
                continue
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "await":
        run_await(sys.argv[2], float(sys.argv[3]) if len(sys.argv) > 3 else 3600)
    elif len(sys.argv) == 2 and sys.argv[1] == "watch":
        run_watch()
    else:
        print(__doc__)
        sys.exit(2)
