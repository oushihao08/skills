#!/usr/bin/env python3
"""Local AGY/Codex session discovery, change-only monitoring and explicit message delivery."""
import argparse
import hashlib
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys
import time
import uuid

sys.dont_write_bytecode = True


def emit(value):
    print(json.dumps(value, ensure_ascii=False, default=str), flush=True)


def message_input():
    if sys.stdin.isatty():
        raise ValueError("pipe the message or use a quoted heredoc on stdin")
    message = sys.stdin.read(262145)
    if not message.strip() or len(message) > 262144 or "\0" in message:
        raise ValueError("message must contain 1–262144 characters and no NUL")
    return message.removesuffix("\n")


def candidates(provider, query, limit):
    if provider == "codex":
        from codex_side import list_sessions
        return list_sessions(query, limit)
    from agy_reader import list_sessions
    source = None if provider == "agy" else provider
    return list_sessions(query, limit, source=source)


def resolve(provider, target):
    rows = candidates(provider, target, 100)
    exact = [r for r in rows if r["id"] == target or r["title"] == target]
    if len(exact) != 1:
        emit({"state": "ambiguous" if len(exact) > 1 else "no_exact_match",
              "candidates": [{k: r[k] for k in ("source","id","title")} for r in rows[:20]]})
        return None
    return exact[0]


def read(row):
    if row["source"] == "codex":
        from codex_side import read_session
    else:
        from agy_reader import read_session
    return read_session(row)


def watch(row, seconds, interval, until_idle):
    if seconds < 0 or not 1 <= interval <= 60:
        raise ValueError("seconds >= 0, interval must be 1–60 seconds")
    deadline = time.monotonic() + seconds
    previous = None
    while True:
        snapshot = read(row)
        if snapshot != previous:
            emit({"event": "snapshot", "observed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                  "session": snapshot})
            previous = snapshot
        if until_idle and snapshot.get("status") in {
                "CASCADE_RUN_STATUS_IDLE", "completed", "interrupted", "failed"}:
            emit({"event": "settled_snapshot", "status": snapshot["status"], "id": row["id"]})
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            emit({"event": "window_ended", "id": row["id"]})
            return
        time.sleep(min(interval, remaining))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="op", required=True)
    providers = ("agy", "agy-desktop", "agy-cli", "codex")
    for name in ("list", "show", "watch", "send", "verify", "call"):
        sub = subs.add_parser(name)
        sub.add_argument("provider", choices=(("agy", "codex") if name == "call" else ("agy-desktop",) if name == "verify" else providers))
        if name == "list":
            sub.add_argument("query", nargs="?", default="")
            sub.add_argument("--limit", type=int, default=12)
        elif name == "call":
            sub.add_argument("--cwd", type=Path, required=True)
            sub.add_argument("--work", action="store_true", help="allow implementation in the chosen workspace")
        else:
            sub.add_argument("target", help="exact title or UUID (send requires UUID)")
        if name == "send":
            sub.add_argument("--idle-cli", action="store_true", help="direct turn in a verified idle Codex CLI, instead of queue")
            sub.add_argument("--work", action="store_true", help="allow workspace writes for --idle-cli")
        if name == "verify":
            sub.add_argument("--after-step", type=int, required=True)
        if name == "watch":
            sub.add_argument("--until-idle", action="store_true")
            sub.add_argument("--seconds", type=int, default=60)
            sub.add_argument("--interval", type=int, default=5)
    args = parser.parse_args()
    if args.op == "call":
        from new_call import call
        return call(args.provider, message_input(), args.cwd, args.work, emit)
    if args.op == "list":
        if not 1 <= args.limit <= 200:
            raise ValueError("limit must be 1–200")
        emit(candidates(args.provider, args.query, args.limit))
        return 0
    if args.op in ("send", "verify") and str(uuid.UUID(args.target)) != args.target:
        raise ValueError("resolve the title first; send requires the canonical UUID")
    row = resolve(args.provider, args.target)
    if row is None:
        return 2
    if args.op == "show":
        emit(read(row))
    elif args.op == "watch":
        watch(row, args.seconds, args.interval, args.until_idle)
    elif args.op == "verify":
        digest = hashlib.sha256(message_input().encode()).hexdigest()
        latest = read(row).get("latest_user") or {}
        seen = latest.get("step", -1) > args.after_step and latest.get("sha256") == digest
        emit({"state": "observed_in_thread" if seen else "unconfirmed", "id": row["id"],
              "latest_user_step": latest.get("step"), "delivery_verified": seen})
        return 0 if seen else 1
    else:
        if args.work and not args.idle_cli:
            raise ValueError("--work on send requires --idle-cli")
        if args.idle_cli:
            if row["source"] != "codex":
                raise ValueError("--idle-cli applies only to Codex CLI sessions")
            from codex_side import resume_idle_cli
            receipt = resume_idle_cli(row, message_input(), work=args.work)
            emit(receipt)
            return 0 if receipt.get("state") in ("answered", "replied") else 1
        if row["source"] == "codex":
            from codex_side import send
        else:
            from agy_send import send
        if row["source"] == "agy-desktop":
            anchor = read(row)
            baseline = max(x for x in (-1, anchor.get("last_step"), anchor.get("last_user_step"),
                                       (anchor.get("latest_user") or {}).get("step")) if x is not None)
        receipt = send(row, message_input())
        if row["source"] == "agy-desktop":
            receipt["verify_after_step"] = max(baseline, receipt.get("before_user_step", -1))
        emit(receipt)
        state = receipt.get("state") or receipt.get("status")
        if state == "awaiting_desktop_ui":
            return 3
        if state not in ("queued", "observed_in_thread", "replied", "answered"):
            return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (ValueError, OSError, LookupError, sqlite3.Error, RuntimeError) as error:
        emit({"error": str(error)})
        sys.exit(1)
