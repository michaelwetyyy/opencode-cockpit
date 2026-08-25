#!/usr/bin/env python3
"""One-shot, read-only OpenCode session and subagent status snapshot.

Usage:
  oc-check.py <session-id|title> [--self-only] [--no-text] [--json]

This command performs bounded GET requests only. It never dispatches, nudges,
waits, polls, edits dashboard state, or changes a session.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.parse
import urllib.request


BASE = "http://127.0.0.1:4096"
AUTH_FILE = os.path.expanduser("~/.config/opencode/.serve-auth")
MAX_CHILDREN = 12


def auth_headers() -> dict[str, str]:
    try:
        password = open(AUTH_FILE, encoding="utf-8").read().strip()
    except OSError as exc:
        raise SystemExit(f"ERROR cannot read OpenCode control-plane auth: {exc}")
    token = base64.b64encode(f"opencode:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def get(path: str):
    request = urllib.request.Request(BASE + path, headers=auth_headers())
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read().decode())
    except Exception as exc:
        raise SystemExit(f"ERROR OpenCode control plane unavailable: {exc}")


def updated_ms(session: dict) -> int:
    stamp = session.get("time") or {}
    return int(stamp.get("updated") or stamp.get("created") or 0)


def age_label(stamp_ms: int) -> str:
    seconds = max(0, int(time.time() - stamp_ms / 1000)) if stamp_ms else 0
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{seconds // 60}m"
    if seconds < 172800:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def resolve(target: str, sessions: list[dict]) -> dict:
    by_id = [session for session in sessions if session.get("id") == target]
    if by_id:
        return by_id[0]

    folded = target.casefold()
    exact = [session for session in sessions
             if str(session.get("title") or "").casefold() == folded]
    if len(exact) == 1:
        return exact[0]

    partial = [session for session in sessions
               if folded in str(session.get("title") or "").casefold()]
    if len(partial) == 1:
        return partial[0]

    matches = exact or partial
    if matches:
        print("ERROR ambiguous session; use one exact id:", file=sys.stderr)
        for session in sorted(matches, key=updated_ms, reverse=True)[:10]:
            print(f"  {session.get('id')}  {session.get('title')}", file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(f"ERROR no OpenCode session matches {target!r}")


def text_snippet(message: dict, enabled: bool) -> str | None:
    if not enabled:
        return None
    for part in message.get("parts") or []:
        if part.get("type") == "text" and str(part.get("text") or "").strip():
            return " ".join(str(part["text"]).split())[:180]
    return "(tool-only or no text)"


def inspect(session: dict, statuses: dict, include_text: bool) -> dict:
    sid = session.get("id")
    messages = get(f"/session/{urllib.parse.quote(str(sid), safe='')}/message?limit=6") or []
    todos = get(f"/session/{urllib.parse.quote(str(sid), safe='')}/todo") or []
    last = messages[-1] if messages else {}
    info = last.get("info") or {}
    stamp = info.get("time") or {}
    last_ms = int(stamp.get("updated") or stamp.get("completed")
                  or stamp.get("created") or updated_ms(session))
    role = info.get("role") or "none"
    completed = bool(stamp.get("completed") or info.get("completed"))
    busy = (statuses.get(sid) or {}).get("type") == "busy"

    if busy:
        state = "WORKING"
    elif role == "assistant" and not completed:
        state = "POSSIBLY_STALLED" if time.time() * 1000 - last_ms > 300_000 else "THINKING"
    elif role == "user":
        state = "UNANSWERED" if time.time() * 1000 - last_ms > 600_000 else "QUEUED"
    elif role == "assistant" and completed:
        state = "IDLE"
    else:
        state = "UNKNOWN"

    open_todos = []
    for todo in todos:
        done = (todo.get("completed") is True
                or str(todo.get("status") or "").lower() == "completed")
        if not done:
            title = str(todo.get("content") or todo.get("title") or "").strip()
            if title:
                open_todos.append(title[:100])

    model = session.get("model")
    if isinstance(model, dict):
        provider = model.get("providerID") or model.get("provider") or ""
        model_id = model.get("modelID") or model.get("id") or ""
        model = f"{provider}/{model_id}".strip("/")

    result = {
        "id": sid,
        "title": session.get("title") or sid,
        "agent": session.get("agent") or info.get("agent"),
        "model": model,
        "state": state,
        "age": age_label(last_ms),
        "last_role": role,
        "last_turn_completed": completed,
        "open_todos": open_todos,
    }
    snippet = text_snippet(last, include_text)
    if snippet is not None:
        result["last_text"] = snippet
    return result


def render(item: dict, prefix: str = "") -> None:
    todo = f"; open_todos={len(item['open_todos'])}" if item["open_todos"] else ""
    agent = f"; agent={item['agent']}" if item.get("agent") else ""
    print(f"{prefix}{item['state']} {item['title']} ({item['id']}); age={item['age']}"
          f"{todo}{agent}")
    if item.get("last_text"):
        print(f"{prefix}  last: {item['last_text']}")
    for title in item["open_todos"][:3]:
        print(f"{prefix}  todo: {title}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", help="exact session id, exact title, or unique title fragment")
    parser.add_argument("--self-only", action="store_true",
                        help="omit direct child subagents")
    parser.add_argument("--no-text", action="store_true",
                        help="omit the latest text snippet")
    parser.add_argument("--json", action="store_true",
                        help="emit compact machine-readable JSON")
    args = parser.parse_args()

    sessions = get("/session") or []
    statuses = get("/session/status") or {}
    parent = resolve(args.target, sessions)
    result = inspect(parent, statuses, not args.no_text)

    children = []
    omitted = 0
    if not args.self_only:
        candidates = [session for session in sessions
                      if session.get("parentID") == parent.get("id")]
        candidates.sort(key=updated_ms, reverse=True)
        omitted = max(0, len(candidates) - MAX_CHILDREN)
        children = [inspect(session, statuses, not args.no_text)
                    for session in candidates[:MAX_CHILDREN]]

    payload = {"session": result, "children": children,
               "children_omitted": omitted, "read_only": True}
    if args.json:
        print(json.dumps(payload, separators=(",", ":"), ensure_ascii=False))
    else:
        render(result)
        if children:
            print(f"CHILDREN {len(children)} shown" +
                  (f"; {omitted} older omitted" if omitted else ""))
            for child in children:
                render(child, "  ")
        else:
            print("CHILDREN none")
        print("READ_ONLY one-shot snapshot; no dispatch, nudge, wait, or polling")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
