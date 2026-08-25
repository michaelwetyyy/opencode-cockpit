#!/usr/bin/env python3
"""Atomic ownership register for OpenCode orchestration scopes.

This is the only supported active-scope ownership interface. It never talks to
the OpenCode server and never reads credentials.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import sys
import tempfile
from pathlib import Path


REGISTER = Path(os.environ.get(
    "OC_OWNERSHIP_REGISTER",
    Path.home() / ".config" / "opencode" / "ownership.json",
)).expanduser()
LOCK = REGISTER.with_suffix(".lock")
SCOPE_RE = re.compile(r"^[a-z0-9][a-z0-9._:/-]{2,159}$")
OWNER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,79}$")
SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,159}$")
RESULTS = {"completed", "cancelled", "blocked", "superseded"}
DEFAULT_LEASE_HOURS = 12


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def lease_expires_at(hours: int) -> str:
    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=hours)
    return expires.isoformat(timespec="seconds")


def validate_lease_hours(value: str) -> int:
    hours = int(value)
    if not 1 <= hours <= 168:
        raise argparse.ArgumentTypeError("lease hours must be between 1 and 168")
    return hours


def validate_scope(value: str) -> str:
    if not SCOPE_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(
            "scope must be 3-160 lowercase characters using a-z, 0-9, . _ : / -"
        )
    return value


def validate_owner(value: str) -> str:
    if not OWNER_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(
            "owner must be 2-80 lowercase characters using a-z, 0-9, . _ -"
        )
    return value


def validate_session(value: str) -> str:
    if not SESSION_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(
            "session must be 3-160 characters using A-Z, a-z, 0-9, . _ : -"
        )
    return value


def load_register() -> dict:
    try:
        data = json.loads(REGISTER.read_text())
    except FileNotFoundError:
        data = {"version": 1, "active": {}, "history": []}
    if not isinstance(data, dict) or data.get("version") != 1:
        raise SystemExit("ownership register has an unsupported schema")
    if not isinstance(data.get("active"), dict) or not isinstance(data.get("history"), list):
        raise SystemExit("ownership register is malformed")
    return data


def save_register(data: dict) -> None:
    REGISTER.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".ownership-", suffix=".json", dir=REGISTER.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(name, 0o600)
        os.replace(name, REGISTER)
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def claim_is_expired(claim: dict) -> bool:
    raw_expiry = claim.get("lease_expires_at")
    if not raw_expiry:
        return False
    try:
        expiry = dt.datetime.fromisoformat(raw_expiry)
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return False
    return expiry <= dt.datetime.now(dt.timezone.utc)


def expire_stale_claims(data: dict) -> bool:
    """Archive expired leased claims during a mutating registry operation."""
    expired = [(scope, claim) for scope, claim in data["active"].items()
               if claim_is_expired(claim)]
    if not expired:
        return False
    released_at = utc_now()
    for scope, claim in expired:
        data["history"].append({
            **claim,
            "scope": scope,
            "released_at": released_at,
            "result": "cancelled",
            "release_reason": "lease-expired",
        })
        del data["active"][scope]
    data["history"] = data["history"][-500:]
    return True


def identity_matches(existing: dict, args: argparse.Namespace, *, thread_optional: bool) -> bool:
    expected = {
        "owner": args.owner,
        "agent": args.agent,
        "session": args.session,
    }
    if (not thread_optional or args.thread is not None
            or existing.get("thread") is not None):
        expected["thread"] = args.thread
    return all(existing.get(key) == value for key, value in expected.items())


def requested_identity_matches(existing: dict, args: argparse.Namespace) -> bool:
    if existing.get("owner") != args.owner:
        return False
    for key in ("agent", "session", "thread"):
        expected = getattr(args, key, None)
        if expected is not None and existing.get(key) != expected:
            return False
    return True


def release_identity_matches(existing: dict, args: argparse.Namespace) -> bool:
    if existing.get("lease_expires_at"):
        return identity_matches(existing, args, thread_optional=True)
    return requested_identity_matches(existing, args)


class locked_register:
    def __enter__(self) -> dict:
        LOCK.parent.mkdir(parents=True, exist_ok=True)
        self.handle = LOCK.open("a+")
        fcntl.flock(self.handle, fcntl.LOCK_EX)
        self.data = load_register()
        return self.data

    def __exit__(self, exc_type, exc, tb) -> None:
        fcntl.flock(self.handle, fcntl.LOCK_UN)
        self.handle.close()


def emit(payload: dict) -> None:
    print(json.dumps(payload, sort_keys=True))


def cmd_list(_: argparse.Namespace) -> int:
    with locked_register() as data:
        active = {scope: claim for scope, claim in data["active"].items()
                  if not claim_is_expired(claim)}
        expired = {scope: claim for scope, claim in data["active"].items()
                   if claim_is_expired(claim)}
        emit({"active": active, "expired": expired, "count": len(active)})
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    with locked_register() as data:
        claim = data["active"].get(args.scope)
        expired = claim is not None and claim_is_expired(claim)
        emit({"scope": args.scope, "owned": claim is not None and not expired,
              "claim": None if expired else claim,
              "expired_claim": claim if expired else None})
    return 0 if claim is not None and not expired else 1


def cmd_claim(args: argparse.Namespace) -> int:
    with locked_register() as data:
        expired = expire_stale_claims(data)
        existing = data["active"].get(args.scope)
        if existing is not None:
            if not args.strict and identity_matches(existing, args, thread_optional=False):
                if expired:
                    save_register(data)
                emit({"status": "already-owned", "scope": args.scope, "claim": existing})
                return 0
            if expired:
                save_register(data)
            emit({"status": "conflict", "scope": args.scope, "claim": existing})
            return 3
        claim = {
            "owner": args.owner,
            "summary": args.summary,
            "claimed_at": utc_now(),
            "lease_expires_at": lease_expires_at(args.lease_hours),
        }
        if args.thread:
            claim["thread"] = args.thread
        if args.agent:
            claim["agent"] = args.agent
        if args.session:
            claim["session"] = args.session
        data["active"][args.scope] = claim
        save_register(data)
        emit({"status": "claimed", "scope": args.scope, "claim": claim})
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    with locked_register() as data:
        existing = data["active"].get(args.scope)
        if existing is None or claim_is_expired(existing):
            emit({"status": "not-owned", "scope": args.scope,
                  "expired_claim": existing if existing is not None else None})
            return 4
        if not identity_matches(existing, args, thread_optional=True):
            emit({"status": "conflict", "scope": args.scope, "claim": existing})
            return 3
        emit({"status": "verified", "scope": args.scope, "claim": existing})
    return 0


def cmd_refresh(args: argparse.Namespace) -> int:
    with locked_register() as data:
        expired = expire_stale_claims(data)
        existing = data["active"].get(args.scope)
        if existing is None:
            if expired:
                save_register(data)
            emit({"status": "not-owned", "scope": args.scope})
            return 4
        if not identity_matches(existing, args, thread_optional=True):
            if expired:
                save_register(data)
            emit({"status": "conflict", "scope": args.scope, "claim": existing})
            return 3
        existing["refreshed_at"] = utc_now()
        existing["lease_expires_at"] = lease_expires_at(args.lease_hours)
        save_register(data)
        emit({"status": "refreshed", "scope": args.scope, "claim": existing})
    return 0


def cmd_release(args: argparse.Namespace) -> int:
    with locked_register() as data:
        expired = expire_stale_claims(data)
        existing = data["active"].get(args.scope)
        if existing is None:
            if expired:
                save_register(data)
            emit({"status": "not-owned", "scope": args.scope})
            return 4
        if not release_identity_matches(existing, args):
            if expired:
                save_register(data)
            emit({"status": "conflict", "scope": args.scope, "claim": existing})
            return 3
        archived = {
            **existing,
            "scope": args.scope,
            "released_at": utc_now(),
            "result": args.result,
        }
        data["history"].append(archived)
        data["history"] = data["history"][-500:]
        del data["active"][args.scope]
        save_register(data)
        emit({"status": "released", "scope": args.scope, "result": args.result})
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    list_p = sub.add_parser("list", help="list active ownership claims")
    list_p.set_defaults(func=cmd_list)
    check = sub.add_parser("check", help="check one exact scope")
    check.add_argument("--scope", required=True, type=validate_scope)
    check.set_defaults(func=cmd_check)
    claim = sub.add_parser("claim", help="atomically claim one exact scope")
    claim.add_argument("--scope", required=True, type=validate_scope)
    claim.add_argument("--owner", required=True, type=validate_owner)
    claim.add_argument("--summary", required=True)
    claim.add_argument("--thread")
    claim.add_argument("--agent", type=validate_owner)
    claim.add_argument("--session", type=validate_session)
    claim.add_argument(
        "--lease-hours", type=validate_lease_hours, default=DEFAULT_LEASE_HOURS,
    )
    claim.add_argument(
        "--strict",
        action="store_true",
        help="fail when the exact scope is already active, including for the same owner",
    )
    claim.set_defaults(func=cmd_claim)
    verify = sub.add_parser("verify", help="verify exact preclaimed ownership")
    verify.add_argument("--scope", required=True, type=validate_scope)
    verify.add_argument("--owner", required=True, type=validate_owner)
    verify.add_argument("--agent", required=True, type=validate_owner)
    verify.add_argument("--session", required=True, type=validate_session)
    verify.add_argument("--thread")
    verify.set_defaults(func=cmd_verify)
    refresh = sub.add_parser("refresh", help="refresh an exactly matching lease")
    refresh.add_argument("--scope", required=True, type=validate_scope)
    refresh.add_argument("--owner", required=True, type=validate_owner)
    refresh.add_argument("--agent", required=True, type=validate_owner)
    refresh.add_argument("--session", required=True, type=validate_session)
    refresh.add_argument("--thread")
    refresh.add_argument(
        "--lease-hours", type=validate_lease_hours, default=DEFAULT_LEASE_HOURS,
    )
    refresh.set_defaults(func=cmd_refresh)
    release = sub.add_parser("release", help="release a scope owned by this owner")
    release.add_argument("--scope", required=True, type=validate_scope)
    release.add_argument("--owner", required=True, type=validate_owner)
    release.add_argument("--agent", type=validate_owner)
    release.add_argument("--session", type=validate_session)
    release.add_argument("--thread")
    release.add_argument("--result", required=True, choices=sorted(RESULTS))
    release.set_defaults(func=cmd_release)
    return p


def main() -> int:
    args = parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
