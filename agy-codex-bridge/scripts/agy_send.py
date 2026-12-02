"""Deliver one message to a pinned AGY CLI session or prepare a native desktop handoff.

Called by the bridge's send command. Never edits the conversation stores. A CLI
turn uses the user's regular AGY settings and permissions, and waits for its reply.
"""
import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import UUID


STORES = {"agy-desktop": "antigravity", "agy-cli": "antigravity-cli"}


def _summary(source, conversation_id):
    root = Path.home() / ".gemini" / STORES[source]
    path = root / "conversation_summaries.db"

    def lookup(mode):
        with closing(sqlite3.connect(path.as_uri() + mode, uri=True, timeout=3)) as db:
            db.row_factory = sqlite3.Row
            return db.execute(
                "SELECT title,status,not_fully_idle,killed,workspace_uris,project_id,"
                "last_user_input_step_index,app_data_dir FROM conversation_summaries "
                "WHERE conversation_id=?", (conversation_id,)
            ).fetchone()

    try:
        row = lookup("?mode=ro")
    except sqlite3.OperationalError as exc:
        # Some SQLite builds cannot open a checkpointed WAL-mode file read-only
        # when its sidecars are absent. Never ignore a live WAL.
        wal = Path(str(path) + "-wal")
        before = path.stat()
        if getattr(exc, "sqlite_errorname", "") != "SQLITE_CANTOPEN" or wal.exists():
            raise
        row = lookup("?mode=ro&immutable=1")
        after = path.stat()
        if wal.exists() or (before.st_ino, before.st_mtime_ns, before.st_size) != (
                after.st_ino, after.st_mtime_ns, after.st_size):
            raise RuntimeError("AGY store changed while reading; resolve target again.")
    if row is None or row["app_data_dir"] not in ("", STORES[source]):
        raise ValueError("Session absent from the requested native profile or owned by another profile.")
    return row


def send(row, message):
    source = row["source"]
    session_id = str(UUID(row["id"]))
    if source not in STORES or not message.strip():
        raise ValueError("Expected an AGY session and a nonempty message.")
    current = _summary(source, session_id)
    receipt = {"source": source, "id": session_id, "title": current["title"],
               "before_user_step": current["last_user_input_step_index"]}
    if source == "agy-desktop":
        return {**receipt, "status": "awaiting_desktop_ui", "sent": False,
                "app": "Antigravity", "conversation_path": "/c/" + session_id,
                "project_id": current["project_id"], "native_status": current["status"]}

    # The lock coordinates bridge callers. Native AGY remains the owner of its
    # own session and can still independently report that the session is busy.
    lock_dir = Path.home() / ".cache" / "agy-codex-bridge"
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (lock_dir / (session_id + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {**receipt, "status": "bridge_send_in_progress", "sent": False}
        current = _summary(source, session_id)
        receipt["before_user_step"] = current["last_user_input_step_index"]
        if current["status"] != "CASCADE_RUN_STATUS_IDLE" or current["not_fully_idle"] or current["killed"]:
            return {**receipt, "status": "not_resumable_now", "sent": False,
                    "native_status": current["status"]}

        # Check the CLI itself names the same saved UUID before resuming. Some
        # installations index old migrated sessions in summaries but not the CLI.
        agy = shutil.which("agy")
        if not agy:
            raise ValueError("agy executable not found on PATH.")
        listing = subprocess.run([agy, "conversations", "list", "--limit", "0"],
                                 capture_output=True, text=True, timeout=30)
        if listing.returncode or not any(line.split()[:1] == [session_id]
                                         for line in listing.stdout.splitlines()):
            return {**receipt, "status": "not_in_native_cli_listing", "sent": False}

        # Resuming from another project's cwd can apply the wrong filesystem
        # context. Restore the recorded workspace instead of using bridge cwd.
        folders = json.loads(current["workspace_uris"] or "[]")
        if not isinstance(folders, list) or not folders:
            return {**receipt, "status": "requires_original_workspace", "sent": False}
        paths = []
        for folder in folders:
            uri = urlsplit(folder)
            path = Path(unquote(uri.path))
            if (uri.scheme != "file" or uri.netloc not in ("", "localhost")
                    or not path.is_absolute() or not path.is_dir()):
                return {**receipt, "status": "requires_original_workspace", "sent": False}
            paths.append(path)
        cwd = paths[0]

        # stream-json carries the message through stdin, not shell syntax or
        # process arguments. Do not capture/disclose internal steps or stderr.
        argv = [agy, "--conversation", session_id, "--input-format", "stream-json",
                "--output-format", "stream-json", "--disable-slash-commands", "--print="]
        for path in paths[1:]:
            argv.extend(["--add-dir", os.fspath(path)])
        with subprocess.Popen(argv, cwd=os.fspath(cwd), stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, encoding="utf-8", errors="replace") as proc:
            result, returned_id = {}, None
            try:
                proc.stdin.write(json.dumps({"event": "user", "message": {"content": message}}) + "\n")
                proc.stdin.close()
                for line in proc.stdout:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    if event.get("event") == "init":
                        returned_id = event.get("conversation_id")
                    elif event.get("event") == "result" and isinstance(event.get("result"), dict):
                        result = event["result"]
                        returned_id = result.get("conversation_id") or returned_id
                code = proc.wait()
            except (BrokenPipeError, OSError):
                return {**receipt, "status": "delivery_unknown", "sent": None}
            finally:
                if proc.poll() is None:
                    proc.terminate()
        if code == 0 and returned_id == session_id and result.get("status") == "SUCCESS":
            return {**receipt, "status": "replied", "sent": True,
                    "reply": result.get("response"), "result_status": result.get("status")}
        return {**receipt, "status": "delivery_unknown", "sent": None,
                "exit_code": code, "matched_id": returned_id == session_id,
                "result_status": result.get("status")}
