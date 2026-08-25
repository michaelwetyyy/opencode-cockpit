#!/usr/bin/env python3
"""oc-cockpit: renders cockpit views for the oc-hub pane.

Views:
  live  — orchestrator availability + worker activity graph
  board — task overview: todo lists per lane and worker

Usage: oc-cockpit.py <live|board> <port> [all|active]
  filter=active hides worker rows that are "✓ clear" and older than
  ACTIVE_SECS (lanes are always shown).

Truth sources are instance-independent (storage-backed API + durable ledger).
"""
import base64
import json
import os
import re
import sys
import time
import urllib.request

PORT = sys.argv[2] if len(sys.argv) > 2 else "4096"
VIEW = sys.argv[1] if len(sys.argv) > 1 else "live"
FILTER = (sys.argv[3] if len(sys.argv) > 3 else "all").strip().lower()
BASE = f"http://127.0.0.1:{PORT}"
HOME = os.path.expanduser("~")
LEDGER = f"{HOME}/.config/opencode/sessions.md"
STATE_F = f"{HOME}/.config/opencode/.cockpit-state.json"

LANES = [
    ("control", "ox-alpha"),
    ("work", "th-orchestrator"),
    ("homelab", "homelab-orchestrator"),
    ("personal", "org-orchestrator"),
    ("hands-off", "auto"),
]
# headless capacity replicas (Codex dispatch targets) shown in the POOL section
POOL_LANES = ("work", "homelab", "personal")
ACTIVE_SECS = 60        # newest assistant generation produced tokens within this = working
STALL_SECS = 300
UNANSWERED_SECS = 150
SILENT_SECS = 90        # FINISHED assistant turn with ZERO output older than this = silent death
INFLIGHT_HUNG_SECS = 300  # unfinished turn frozen this long = hung (nudge); before that it is THINKING, never flagged
THINKING_WATCH_SECS = 120  # in-flight but zero part progress this long -> shown as stale, not healthy
DEAD_TURN_SECS = 45        # unfinished turn + NOT busy this long = interrupted corpse, nudge now
_STATUS = {}  # per-render cache of GET /session/status
# Generation window: show every worker that worked during the orchestrator's
# last N turns (a turn = one real user dispatch; machine nudges don't count).
# Not time-based — workers rotate off only when newer turns push them out.
TURNS_SHOWN = int(os.environ.get("OC_COCKPIT_TURNS", "2"))
NUDGE_SPACING = 600
NUDGE_MAX = 3
FAST_RETRY_SECS = 60     # empty-generation flap: hard-interrupt + re-nudge cadence
FAST_RETRY_BURST = 3     # fast attempts before falling back to NUDGE_SPACING;
                         # fast retries do NOT consume the STUCK budget
# user-role messages starting with these are machine-injected, not turns
TURN_NOISE_PREFIXES = ("COCKPIT RESUME NUDGE", "FLEET NOTICE")

DEFAULT_MODEL = "opencode/x-preview-f-free"          # fallback if GET /config fails
FLEET_MODEL = DEFAULT_MODEL                          # live fleet default, set in main()
MODEL_TAG = DEFAULT_MODEL.split("/", 1)[-1]          # derived from FLEET_MODEL in main()
NOTIFY_SUPPRESS_SECS = 900   # repeats of the same kind:key suppressed within
NOTIFY_PRUNE_SECS = 86400    # notification dedup keys forgotten after
SAMPLE_CAP = 90              # per-lane activity samples kept in state
SPARK_SLOTS = 12             # sparkline buckets
SPARK_SLOT_SECS = 300        # 12 x 300s = last 60 minutes
BURN_MIN_DT = 60             # min seconds between __tok samples for burn rate

PENDING_NOTIFY = []          # NOTIFY| lines flushed after ALL other output

B, D, R = "\033[1m", "\033[2m", "\033[0m"
G, Y, C, RED = "\033[32m", "\033[33m", "\033[36m", "\033[31m"
M = "\033[35m"


def serve_auth_headers():
    pw = os.environ.get("OPENCODE_SERVER_PASSWORD")
    if not pw:
        try:
            with open(f"{HOME}/.config/opencode/.serve-auth") as f:
                pw = f.read().strip()
        except Exception:
            pw = ""
    if not pw:
        return {}
    token = base64.b64encode(f"opencode:{pw}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def get(path):
    req = urllib.request.Request(BASE + path, headers=serve_auth_headers())
    try:
        with urllib.request.urlopen(req, timeout=4) as r:
            return json.loads(r.read().decode())
    except Exception:
        return None


def sess_updated(s):
    t = s.get("time") or {}
    return t.get("updated") or t.get("created") or s.get("updated") or 0


def post_async(sid, text):
    body = json.dumps({"parts": [{"type": "text", "text": text}]}).encode()
    req = urllib.request.Request(
        f"{BASE}/session/{sid}/prompt_async", data=body,
        headers={"Content-Type": "application/json",
                 **serve_auth_headers()}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status == 204
    except Exception:
        return False


def fmt_age(ms):
    s = max(0.0, (time.time() * 1000 - ms) / 1000)
    if s < 90:
        return f"{int(s)}s"
    if s < 5400:
        return f"{int(s // 60)}m"
    if s < 172800:
        return f"{int(s // 3600)}h"
    return f"{int(s // 86400)}d"


def fmt_tok(n):
    n = float(n)
    if n >= 1e9:
        return f"{n / 1e9:.1f}G"
    if n >= 1e6:
        return f"{n / 1e6:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return f"{int(n)}"


ZERO_TOK = {"input": 0, "output": 0, "cache_read": 0, "cost": 0.0}


def sess_tokens(s):
    t = s.get("tokens") or {}
    c = t.get("cache") or {}
    cost = s.get("cost") or 0
    return {
        "input": t.get("input") or 0,
        "output": t.get("output") or 0,
        "cache_read": c.get("read") or 0,
        "cost": cost if isinstance(cost, (int, float)) else 0,
    }


def add_tok(a, b):
    return {
        "input": a["input"] + b["input"],
        "output": a["output"] + b["output"],
        "cache_read": a["cache_read"] + b["cache_read"],
        "cost": a["cost"] + b["cost"],
    }


def tok_tag(t):
    tot = t["input"] + t["output"]
    if not tot:
        return ""
    out = f"{D}{fmt_tok(tot)} tok{R}"
    if t["cost"]:
        out += f" {D}${t['cost']:.2f}{R}"
    return "   " + out


def session_model(s):
    """Defensively extract (full_model_string, model_id) from a session.

    Shape observed on the wire: {"providerID": ..., "id"/"modelID": ...};
    older builds may carry a plain "provider/model" string instead.
    """
    m = s.get("model")
    if isinstance(m, dict):
        mid = m.get("id") or m.get("modelID") or m.get("model") or ""
        prov = m.get("providerID") or m.get("provider") or ""
        full = f"{prov}/{mid}" if prov and mid else (mid or json.dumps(m))
        return full, mid
    if isinstance(m, str):
        parts = m.split("/", 1)
        return m, (parts[1] if len(parts) > 1 else m)
    return "", ""


def drift_bit(s):
    """Yellow ⚠ <short_model> when the session drifted off the fleet default."""
    full, mid = session_model(s)
    if not full or MODEL_TAG in full:
        return ""
    short = mid or full
    return f" {Y}⚠ {short}{R}"


def progress_bar(open_n, total):
    """▓▓░░░ d/t style todo progress; caller ensures total > 0."""
    done = max(0, total - open_n)
    filled = round(done / total * 5)
    bar = "▓" * filled + "░" * (5 - filled)
    return f"{bar} {done}/{total}"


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


def emit(st, kind, key, label, msg):
    """Queue a machine-readable NOTIFY| event, deduped per kind:key.

    Repeats within NOTIFY_SUPPRESS_SECS are suppressed; keys older than
    NOTIFY_PRUNE_SECS are pruned.
    """
    now = time.time()
    noted = st.get("__notified")
    if not isinstance(noted, dict):
        noted = {}
        st["__notified"] = noted
    k = f"{kind}:{key}"
    if now - noted.get(k, 0) < NOTIFY_SUPPRESS_SECS:
        return False
    noted[k] = now
    stale = [kk for kk, t in noted.items() if now - t > NOTIFY_PRUNE_SECS]
    for kk in stale:
        del noted[kk]
    PENDING_NOTIFY.append(f"NOTIFY|{kind}|{label}|{msg}")
    RECENT_EVENTS.append(f"{kind} {label}: {msg}")
    return True


# Rolling tail of fleet events, appended to revival nudges so revived
# instances get a "while you were out" brief instead of waking blind.
RECENT_EVENTS = []


def recent_events_tail():
    if not RECENT_EVENTS:
        return ""
    lines = [f"  - {e}" for e in RECENT_EVENTS[-4:]]
    return ("\n\nWhile you were out (recent fleet events):\n" + "\n".join(lines))


def ledger_workers():
    out = {}
    try:
        txt = open(LEDGER).read()
    except Exception:
        return out
    for line in txt.splitlines():
        if "ses_" not in line or "|" not in line:
            continue
        lane_hint = None
        for lane, _ in LANES:
            if lane in line:
                lane_hint = lane
                break
        for sid in re.findall(r"ses_[A-Za-z0-9]+", line):
            out.setdefault(sid, lane_hint)
    return out


def todo_items(sid):
    items = get(f"/session/{sid}/todo") or []
    out = []
    for it in items:
        done = it.get("completed") is True or str(it.get("status", "")).lower() == "completed"
        subj = str(it.get("content") or it.get("title") or "").strip()[:56]
        if subj:
            out.append((done, subj))
    return out


def queue_depth(sid):
    msgs = get(f"/session/{sid}/message?limit=6") or []
    n = 0
    for m in reversed(msgs):
        if ((m or {}).get("info", {}) or {}).get("role") == "user":
            n += 1
        else:
            break
    return n


def last_msg(sid, fallback_ms):
    """Returns (role, age_ms, productive, finished).

    productive is True only when the NEWEST message is an assistant turn that
    shows life: output tokens > 0, non-empty text, tool activity, or an
    unfinished (still-streaming) part tail. finished is True only when the
    newest assistant turn has its step-finish capstone — i.e. the turn ENDED.
    A finished, productless turn is a silent death; an unfinished one is just
    still thinking, however slow. Fetches a few tail messages in ONE request.
    """
    msgs = get(f"/session/{sid}/message?limit=4")
    if not msgs:
        return None, fallback_ms, False, True
    info = (msgs[-1] or {}).get("info", {}) or {}
    t = info.get("time") or {}
    productive = False
    last = msgs[-1] or {}
    li = last.get("info", {}) or {}
    if li.get("role") == "assistant":
        tk = li.get("tokens") or {}
        if isinstance(tk, dict) and (tk.get("output") or 0) > 0:
            productive = True
        parts = last.get("parts", [])
        for p in parts:
            pt = p.get("type")
            if pt == "text" and p.get("text", "").strip():
                productive = True
                break
            # An executing turn accumulates tool parts; a finished turn ends
            # with step-finish. Absent finish + any structure = still alive.
            if pt == "tool":
                productive = True
                break
            if pt and pt not in ("step-start", "reasoning", "step-finish"):
                productive = True
                break
        if parts and parts[-1].get("type") != "step-finish":
            productive = True  # turn still streaming
    finished = bool(
        li.get("role") == "assistant" and last.get("parts")
        and (last["parts"][-1] or {}).get("type") == "step-finish")
    return (info.get("role"),
            (t.get("updated") or t.get("created") or fallback_ms),
            productive, finished)


def zombie_p(sid):
    """True when the server still holds the session 'busy' but its newest
    message has made no progress for STALL_SECS — a provider-killed turn
    whose queue blocks every future prompt until aborted."""
    statuses = get("/session/status") or {}
    if (statuses.get(sid) or {}).get("type") != "busy":
        return False
    msgs = get(f"/session/{sid}/message")
    if not msgs:
        return False
    t = (msgs[-1].get("info", {}) or {}).get("time") or {}
    upd = t.get("updated") or t.get("created") or 0
    return bool(upd) and (time.time() * 1000 - upd) / 1000 > STALL_SECS


def abort_session(sid):
    req = urllib.request.Request(f"{BASE}/session/{sid}/abort",
                                 headers=serve_auth_headers(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status == 200
    except Exception:
        return False


def nudge(sid, label, reason, st, alerts):
    now = time.time()
    rec = st.get(sid) or {}
    count = rec.get("count", 0)
    ts = rec.get("ts", 0)
    fast = rec.get("fast", 0)
    if count >= NUDGE_MAX:
        alerts.append(f"{RED}STUCK{R}: {label} — restarts exhausted, needs you")
        emit(st, "STUCK", sid, label, "restarts exhausted, needs operator")
        return f"{RED}✗ stalled, nudges exhausted{R}"
    # Empty-generation flaps (provider dead-windows) need punch-through:
    # hard-interrupt whatever is half-open, then re-nudge on a 60s cadence.
    # Fast attempts keep their own counter so the STUCK budget survives
    # multi-hour provider bouts.
    fast_mode = fast < FAST_RETRY_BURST and (
        "interrupted" in reason or "zero output" in reason
        or "frozen" in reason or "empty" in reason)
    if fast_mode:
        abort_session(sid)  # hard interrupt — corpses must not queue-clog
        if now - ts < FAST_RETRY_SECS:
            return f"{Y}↻ fast-retry armed ({FAST_RETRY_SECS}s){R}"
    elif zombie_p(sid):
        # Zombie turns bypass nudge spacing: a wedged corpse blocks every
        # queued prompt, so waiting out the spacing window only delays.
        if abort_session(sid):
            alerts.append(f"{Y}ZOMBIE{R}: {label} — wedged turn aborted pre-nudge")
            emit(st, "ZOMBIE", sid, label, "wedged turn aborted before nudge")
            time.sleep(1)
        else:
            alerts.append(f"{RED}ZOMBIE{R}: {label} — abort FAILED, nudge may queue forever")
    elif now - ts < NUDGE_SPACING:
        # cooldown: keep the problem visible in ATTENTION for as long as it
        # lasts (footer persists; only the event feed is deduped)
        emit(st, "COOLDOWN", sid, label,
             f"{reason}; nudge cooldown {fmt_age(ts*1000)}")
        alerts.append(f"{Y}STALLED{R}: {label} — {reason} "
                      f"(cooldown, auto-nudge in {fmt_age((ts+NUDGE_SPACING)*1000)})")
        return f"{Y}⚠ stalled ({D}nudged {fmt_age(ts*1000)} ago{R}{Y}){R}"
    ok = post_async(sid,
        f"COCKPIT RESUME NUDGE — you went quiet with unfinished work ({reason}). "
        "Resume immediately: finish your remaining todos / answer the pending "
        "message. If you are genuinely blocked, reply stating the exact blocker."
        + recent_events_tail())
    if ok:
        if fast_mode:
            st[sid] = {"count": count, "ts": now, "fast": fast + 1}
        else:
            st[sid] = {"count": count + 1, "ts": now}
        alerts.append(
            f"{Y}RESTARTED{R}: {label} — "
            + (f"fast-retry {fast + 1}/{FAST_RETRY_BURST}" if fast_mode
               else f"resume nudge {count + 1}/{NUDGE_MAX}"))
        emit(st, "RETRY", sid, label,
             (f"hard-interrupt + fast-retry {fast + 1}/{FAST_RETRY_BURST}"
              if fast_mode else f"resume nudge {count + 1}/{NUDGE_MAX} sent"))
        return (f"{Y}⚡ interrupted+nudged ({fast + 1}/{FAST_RETRY_BURST}){R}"
                if fast_mode else f"{Y}↻ nudged ({count + 1}/{NUDGE_MAX}){R}")
    return f"{RED}⚠ stalled (nudge failed){R}"


def health_bits(sid, label, updated_ms, alerts, st, allow_nudge=True,
                queued=0, subs_busy=0):
    """Returns (status_word, signal_string) for one session.

    Priority order: (1) working in-session, (2) queued prompts pending,
    (3) handed off to busy workers, (4) stalled/silent/clear heuristics.

    Activity truth = OUTPUT TOKENS: "working" requires the newest assistant
    generation to have produced tokens/text within ACTIVE_SECS. A zero-output
    assistant turn older than SILENT_SECS is a silent death — nudged with a
    resume-in-place cure regardless of transcript timestamps.
    """
    age_s = max(0.0, (time.time() * 1000 - updated_ms) / 1000)
    age = fmt_age(updated_ms)
    role, r_age, productive, finished = last_msg(sid, updated_ms)
    r_age_s = max(0.0, (time.time() * 1000 - r_age) / 1000)

    if role == "assistant" and productive and r_age_s < ACTIVE_SECS:
        if sid in st:
            st.pop(sid, None)  # productive movement resets nudge episode
        qsfx = f"{D} · ⧗{queued} queued{R}" if queued > 0 else ""
        return "working", f"{G}● WORKING in-session{R}{qsfx}", age

    items = todo_items(sid)
    total = len(items)
    open_n = sum(1 for d, _ in items if not d)

    # Problem states ALWAYS outrank delegation state — a wedged orchestrator
    # under busy workers must never masquerade as healthy hand-off.
    if role == "assistant" and not finished:
        # In-flight turn: give it the spinner's patience. THINKING until the
        # freeze threshold, then a hung-nudge. Token counts are irrelevant
        # while streaming — first tokens can take a long time on big contexts.
        _busy = (_STATUS.get(sid) or {}).get("type") == "busy"
        if _busy and r_age_s < INFLIGHT_HUNG_SECS:
            stale = r_age_s >= THINKING_WATCH_SECS
            if not stale:
                return "working", f"{G}● THINKING{R}", age
            return "idle", f"{Y}◌ thinking but no output {fmt_age(r_age)}{R}", age
        if not _busy and r_age_s > DEAD_TURN_SECS:
            if queue_depth(sid) > 0:
                # A command is queued but the turn hasn't started yet (provider
                # latency) — the old unfinished message is stale, not a corpse.
                return "idle", f"{C}◌ resume queued — starting{R}", age
            # Interrupted/aborted/crashed: the turn will never complete on its
            # own and the server is not even running it. Resume immediately —
            # no spinner patience applies to a corpse.
            reason = "your turn was interrupted mid-flight and never finished — resume in place"
            sig = nudge(sid, label, reason, st, alerts)
            emit(st, "DEAD", sid, label, f"interrupted turn {fmt_age(r_age)} ago; nudge sent")
            return "silent", sig, age
        if not _busy:
            if queue_depth(sid) > 0:
                return "idle", f"{C}◌ resume queued — starting{R}", age
            # just-interrupted but too fresh to judge — show it honestly
            return "idle", f"{Y}◌ interrupted {fmt_age(r_age)} ago{R}", age
        reason = "your turn appears frozen mid-generation with no output — resume in place"
        sig = nudge(sid, label, reason, st, alerts)
        emit(st, "HUNG", sid, label, f"in-flight {fmt_age(r_age)} with no progress; nudge sent")
        return "silent", sig, age

    if role == "assistant" and finished and not productive and r_age_s > SILENT_SECS:
        reason = "your final generation produced zero output — resume in place"
        if allow_nudge:
            sig = nudge(sid, label, reason, st, alerts)
            emit(st, "SILENT", sid, label, f"empty generation {fmt_age(r_age)} ago; nudge sent")
        else:
            sig = f"{RED}✗ silent death {fmt_age(r_age)}{R}"
            alerts.append(f"{RED}SILENT{R}: {label} — empty generation {fmt_age(r_age)} ago")
            emit(st, "SILENT", sid, label, f"empty generation {fmt_age(r_age)} ago")
        return "silent", sig, age

    if role == "user" and r_age_s > UNANSWERED_SECS:
        if allow_nudge:
            sig = nudge(sid, label, "your last message is unanswered", st, alerts)
        else:
            sig = f"{RED}✗ unanswered {fmt_age(r_age)}{R}"
            alerts.append(f"{RED}UNANSWERED{R}: {label} — silent {fmt_age(r_age)}")
            emit(st, "UNANSWERED", sid, label, f"silent {fmt_age(r_age)}")
        return "unanswered", sig, age

    if open_n and age_s > STALL_SECS:
        reason = f"{open_n} open todos"
        if allow_nudge:
            sig = nudge(sid, label, reason, st, alerts)
        else:
            sig = f"{Y}⚠ {progress_bar(open_n, total)} open{R}"
            alerts.append(f"{Y}STALLED{R}: {label} — {reason}, idle {age}")
            emit(st, "STALLED", sid, label, f"{reason}, idle {age}")
        return "stalled", sig, age

    if queued > 0:
        return "idle", f"{Y}⏳ {queued} QUEUED — processing next{R}", age

    if subs_busy > 0:
        return "idle", f"{C}◐ HANDED OFF · waiting on {subs_busy} subagent(s){R}", age

    if open_n:
        return "idle", f"{Y}… {progress_bar(open_n, total)}{R}", age
    return "clear", f"{D}✓ clear{R}", age


def turn_window_start(sid):
    """Epoch-ms when the orchestrator's previous turn began (2nd-to-last real
    user message). Workers active after this belong to the visible window.
    Returns 0 when the lane has fewer than N turns (show everything)."""
    msgs = get(f"/session/{sid}/message") or []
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
        if len(bounds) >= TURNS_SHOWN:
            break
    if len(bounds) < TURNS_SHOWN:
        return 0  # fewer turns than the window: nothing rotates out yet
    return bounds[TURNS_SHOWN - 1]


def lane_worker_ids(sid, by_id, children_of, led, lane):
    """Workers that worked during this lane's last TURNS_SHOWN turns."""
    wids = [k["id"] for k in children_of.get(sid, [])]
    for wid, ln in led.items():
        if ln == lane and wid not in wids:
            wids.append(wid)
    cutoff = turn_window_start(sid)
    if not cutoff:
        return [w for w in wids if w in by_id]
    return [
        w for w in wids
        if w in by_id and sess_updated(by_id[w]) >= cutoff
    ]


def record_sample(st, lane, busy01):
    """Append one [unix_ts, busy01] activity sample per lane, capped."""
    now = time.time()
    samples = st.get("__samples")
    if not isinstance(samples, dict):
        samples = {}
        st["__samples"] = samples
    hist = samples.get(lane)
    if not isinstance(hist, list):
        hist = []
    hist.append([int(now), 1 if busy01 else 0])
    samples[lane] = hist[-SAMPLE_CAP:]


def sparkline(samples):
    """Twelve 300s buckets over the last hour: · empty, ▁ idle, ▅ partial,
    █ fully busy; oldest bucket leftmost."""
    now = time.time()
    slots = [[] for _ in range(SPARK_SLOTS)]
    start = now - SPARK_SLOTS * SPARK_SLOT_SECS
    for samp in samples or []:
        try:
            ts, busy = samp[0], samp[1]
        except Exception:
            continue
        idx = int((ts - start) // SPARK_SLOT_SECS)
        if 0 <= idx < SPARK_SLOTS:
            slots[idx].append(1 if busy else 0)
    chars = []
    for bucket in slots:
        if not bucket:
            chars.append("·")
        elif sum(bucket) == 0:
            chars.append("▁")
        elif sum(bucket) == len(bucket):
            chars.append("█")
        else:
            chars.append("▅")
    return "".join(chars)


def burn_tag(st, totals):
    """Dim burn-rate suffix. Recomputed against the __tok anchor when it is
    >= BURN_MIN_DT old, then cached — so every render shows the last known
    rate instead of flapping back to 'warming up' between minute rolls."""
    now = time.time()
    prev = st.get("__tok")
    if isinstance(prev, dict) and prev.get("ts") \
            and now - prev["ts"] >= BURN_MIN_DT:
        delta = max(0, totals["input"] - (prev.get("in") or 0)) \
            + max(0, totals["output"] - (prev.get("out") or 0))
        rate = delta / (now - prev["ts"]) * 60
        st["__burn"] = {"rate": rate, "ts": now}
    cache = st.get("__burn")
    if isinstance(cache, dict) and cache.get("rate") is not None:
        age = max(0, int(now - (cache.get("ts") or 0)))
        return f" · {D}{fmt_tok(cache['rate'])} tok/min ({age}s avg){R}"
    return f" · {D}warming up{R}"


TAG_RE = re.compile(r"\s*\(@?([A-Za-z0-9_.-]+)(?:\s+subagent)?\)\s*$")


def title_tag(title):
    """Split 'Fix things (@portal-dev subagent)' -> ('portal-dev', 'Fix things')."""
    m = TAG_RE.search(title)
    if not m:
        return "", title.strip()
    return m.group(1), TAG_RE.sub("", title).strip()


def render_live(by_title, children_of, by_id, status_unused, alerts, st):
    worker_busy = {}
    worker_tok = {}
    lane_rows = []
    graph = []
    missing = []
    totals = dict(ZERO_TOK)
    observed = {}  # sid -> (status_word, label) for DONE/completion tracking
    led = ledger_workers()

    for lane, agent in LANES:
        s = by_title.get(lane)
        if not s:
            missing.append(f"  {lane:<18} {RED}MISSING — run lane-sessions.sh{R}")
            alerts.append(f"{RED}MISSING LANE{R}: {lane}")
            emit(st, "MISSING_LANE", lane, lane, "run lane-sessions.sh")
            continue
        sid = s["id"]
        upd = sess_updated(s)

        wids = lane_worker_ids(sid, by_id, children_of, led, lane)
        rows, busy_n = [], 0
        now_ms = time.time() * 1000
        for wid in wids:
            w = by_id.get(wid)
            if not w:
                continue
            wupd = sess_updated(w)
            wactive = (now_ms - wupd) / 1000 < ACTIVE_SECS
            if wactive:
                busy_n += 1
            wagent = w.get("agent") or "?"
            wstatus, wsig, wage = health_bits(wid, (w.get("title") or wid)[:32],
                                              wupd, alerts, st)
            observed[wid] = (wstatus, (w.get("title") or wid)[:32])
            rows.append((wid, ((w.get("title") or wid)[:32]), wagent, wupd,
                         wstatus, wsig, wage, queue_depth(wid)))
        if busy_n:
            worker_busy[lane] = busy_n

        status_word, sig, age = health_bits(sid, lane, upd, alerts, st,
                                            allow_nudge=True,
                                            queued=queue_depth(sid),
                                            subs_busy=busy_n)
        observed[sid] = (status_word, lane)
        record_sample(st, lane, 1 if (busy_n or status_word == "working") else 0)

        lane_tok = add_tok(ZERO_TOK, sess_tokens(s))
        for wid, wtitle, wagent, wupd, *_rest in rows:
            w = by_id.get(wid)
            if w:
                lane_tok = add_tok(lane_tok, sess_tokens(w))
            worker_tok[wid] = sess_tokens(w) if w else ZERO_TOK
        totals = add_tok(totals, lane_tok)
        # pool replica glyphs folded into the orchestrator headline
        pool = ""
        if lane in POOL_LANES:
            marks = []
            for n in ("2", "3"):
                t2 = f"{lane}-{n}"
                s2 = by_title.get(t2)
                if not s2:
                    marks.append(f"{RED}×{R}")
                    continue
                w2, _s2, _a2 = health_bits(s2["id"], t2, sess_updated(s2),
                                           alerts, st)
                marks.append({"working": f"{G}●{R}", "idle": f"{Y}◆{R}",
                              "clear": f"{C}○{R}"}.get(w2, f"{RED}✗{R}"))
            pool = "   " + D + "pool" + R + " " + " ".join(marks)
        lane_rows.append((lane, agent, status_word, sig, age, tok_tag(lane_tok),
                          drift_bit(s), sid, pool))

        if rows:
            graph.append((lane, agent, rows))

    print(f"{B}  ORCHESTRATORS{R}")
    for lane, agent, status_word, sig, age, ttag, drb, _sid, pool in lane_rows:
        mark = {"working": f"{G}●{R}", "idle": f"{Y}◆{R}", "clear": f"{C}○{R}"}.get(status_word, f"{C}○{R}")
        spark = sparkline((st.get("__samples") or {}).get(lane))
        extra = drb + (f"  {D}[{spark}]{R}" if spark.replace("·", "") else "")
        print(f"  {mark} {B}{lane:<18}{R} {D}[{agent}]{R}".ljust(46) + f"{sig}{ttag}{extra}{pool}")

    for line in missing:
        print(line)

    print(f"\n{B}  WORKER GRAPH{R}")
    shown_any = False
    for lane, agent, rows in graph:
        visible = [
            r for r in rows
            if not (FILTER == "active" and r[4] == "clear")
        ]
        if not visible:
            continue
        shown_any = True
        print(f"  {B}{lane}{R} {D}[{agent}]{R}")
        for i, (wid, wtitle, wagent, wupd, wstatus, wsig, wage, wq) in enumerate(visible):
            branch = "└─" if i == len(visible) - 1 else "├─"
            tt = tok_tag(worker_tok.get(wid, ZERO_TOK)).replace("   ", " ")
            drb = drift_bit(by_id.get(wid) or {})
            qsfx = f"{D} ⧗{wq}q{R}" if wq else ""
            full_title = ((by_id.get(wid) or {}).get("title") or wtitle)
            tag, wclean_full = title_tag(full_title)
            wclean = wclean_full[:32]
            tpre = f"{D}{M}@{tag}{R} " if tag else ""
            print(f"    {branch} {tpre}{wclean:<32}  {wsig}{tt}{drb}{qsfx}")
    if not shown_any:
        print(f"  {D}(no active workers){R}")

    # Completion events: a previously-busy session observed clear is finished.
    prev_busy = set(st.get("__was_busy") or [])
    new_busy = []
    for sid, (sw, label) in observed.items():
        if sw == "working":
            new_busy.append(sid)
        elif sid in prev_busy:
            if sw == "clear":
                emit(st, "DONE", sid, label, "finished")
            else:
                new_busy.append(sid)  # stalled/idle: completion still pending
    st["__was_busy"] = new_busy

    ttot = totals["input"] + totals["output"]
    tcost = totals["cost"]
    spend = f"{D}spend: {fmt_tok(ttot)} tokens"
    if tcost:
        spend += f" · ${tcost:.2f}"
    print(f"\n  {spend}{R}{burn_tag(st, totals)}")
    return totals


def render_board(by_title, children_of, by_id, alerts, st):
    now_ms = time.time() * 1000
    led = ledger_workers()
    print(f"{B}  TASK BOARD{R} {D}— open [☐] vs done [☑], from live todo lists{R}")
    any_tasks = False

    for lane, agent in LANES:
        s = by_title.get(lane)
        if not s:
            continue
        sid = s["id"]
        block = []
        items = todo_items(sid)
        if items:
            hdr = f"  {B}{lane}{R} {D}[{agent}]{R}"
            hdr += f"  {Y}{progress_bar(sum(1 for d, _ in items if not d), len(items))}{R}"
            block.append(hdr)
            for done, subj in items[:5]:
                mark = f"{D}☑{R}" if done else f"{G}☐{R}"
                block.append(f"    {mark} {subj if not done else D + subj + R}")
            if len(items) > 5:
                block.append(f"    {D}… +{len(items)-5} more{R}")
            any_tasks = True

        wids = lane_worker_ids(sid, by_id, children_of, led, lane)
        for wid in wids:
            w = by_id.get(wid)
            if not w:
                continue
            witems = todo_items(wid)
            wtitle = (w.get("title") or wid)[:36]
            wagent = w.get("agent") or "?"
            if witems:
                tag, wclean = title_tag(wtitle)
                tpre = f"{D}{M}@{tag}{R} " if tag else ""
                whdr = f"    {C}↳{R} {tpre}{wclean}"
                whdr += f"  {Y}{progress_bar(sum(1 for d, _ in witems if not d), len(witems))}{R}"
                block.append(whdr)
                for done, subj in witems[:4]:
                    mark = f"{D}☑{R}" if done else f"{G}☐{R}"
                    block.append(f"        {mark} {subj if not done else D + subj + R}")
                any_tasks = True
            elif (now_ms - sess_updated(w)) / 1000 < ACTIVE_SECS:
                block.append(f"    {C}↳{R} {wtitle} (working, no todo list){R}")
        if block:
            print()
            print("\n".join(block))

    if not any_tasks:
        print(f"\n  {D}(no open todo lists anywhere — ask agents to keep todos current){R}")


def main():
    global FLEET_MODEL, MODEL_TAG, _STATUS
    st = load_state()
    cfg = get("/config")
    m = (cfg or {}).get("model")
    if isinstance(m, str) and m.strip():
        FLEET_MODEL = m.strip()
    MODEL_TAG = FLEET_MODEL.split("/", 1)[-1]
    sessions = get("/session")
    if sessions is None:
        print(f"  ({RED}backend :{PORT} unreachable{R} — oc-rig starts it, or: opencode serve --port {PORT})")
        return
    _STATUS = get("/session/status") or {}
    by_id = {s["id"]: s for s in sessions}
    by_title = {}
    for s in sessions:
        by_title.setdefault(s.get("title"), s)
    children_of = {}
    for s in sessions:
        if s.get("parentID"):
            children_of.setdefault(s["parentID"], []).append(s)

    alerts = []
    totals = None
    if VIEW == "board":
        render_board(by_title, children_of, by_id, alerts, st)
    else:
        totals = render_live(by_title, children_of, by_id, None, alerts, st)

    if alerts:
        print(f"\n{B}  ⚠ ATTENTION{R}")
        for a in alerts[:10]:
            print(f"    • {a}")
    else:
        print(f"\n  {G}✓ nothing stalled, nothing unanswered{R}")

    # Machine-readable events go last, after ALL human-facing output.
    for line in PENDING_NOTIFY:
        print(line)

    if totals is not None:
        # Update the burn-rate anchor only when the previous sample is old
        # enough to be usable (>= BURN_MIN_DT). Overwriting every render kept
        # dt permanently under the threshold -> eternal "warming up".
        prev = st.get("__tok") or {}
        if not prev.get("ts") or time.time() - prev["ts"] >= BURN_MIN_DT:
            st["__tok"] = {
                "ts": int(time.time()),
                "in": totals["input"],
                "out": totals["output"],
            }
    save_state(st)


if __name__ == "__main__":
    main()
