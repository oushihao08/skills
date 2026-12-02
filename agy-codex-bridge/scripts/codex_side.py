"""Codex adapter for the local AGY bridge. Reads SQLite/rollout projections and sends only via codex queue."""

import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import uuid
from collections import deque
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


def _home():
    return Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser().resolve()


def _db(prefix, required=True):
    candidates = [(int(p.stem.rsplit("_", 1)[-1]), p) for p in _home().glob(prefix + "_*.sqlite")
                  if p.stem.rsplit("_", 1)[-1].isdigit()]
    if not candidates:
        if required:
            raise RuntimeError(f"Codex 本机索引缺失: {prefix}_*.sqlite")
        return None
    return max(candidates)[1]


def _connect(path):
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)
    connection.row_factory = sqlite3.Row
    connection.execute("pragma query_only=on")
    return connection


def _iso(epoch, divisor=1):
    return datetime.fromtimestamp(epoch / divisor, timezone.utc).isoformat() if epoch is not None else None


def list_sessions(query="", limit=25):
    """List non-archived top-level chats by literal ID/title substring (exact UUID also finds a child)."""
    with closing(_connect(_db("state"))) as con:
        history = _db("thread_history", required=False)
        status = "'unknown'"
        if history:
            con.execute("attach database ? as history", (history.as_uri() + "?mode=ro",))
            status = """coalesce((select status from history.thread_turns where thread_id=t.id
                         order by rollout_ordinal desc limit 1),'unknown')"""
        cols = {r[1] for r in con.execute("pragma table_info(threads)")}
        title = "coalesce(nullif(t.name,''),t.title)" if "name" in cols else "t.title"
        query = (query or "").strip()
        rows = con.execute(f"""select t.id, {title} as title, t.updated_at, {status} as status
            from threads t where t.archived=0 and (t.id=? or t.source not like '%"subagent"%')
            and (instr(lower({title}),lower(?))>0 or instr(lower(t.id),lower(?))>0)
            order by (t.id=?) desc, ({title}=?) desc, t.updated_at desc, t.id limit ?""",
            (query, query, query, query, query, limit))
        return [dict(id=r["id"], title=r["title"], source="codex", status=r["status"],
                     updated=_iso(r["updated_at"])) for r in rows]


def _user_text(raw):
    return "".join(p["text"] for p in json.loads(raw or "[]")
                   if p.get("type") == "text" and isinstance(p.get("text"), str))


def _snippet(text):
    return text if len(text) <= 1800 else text[:850] + "\n…\n" + text[-900:]


def _paginated(con, row):
    chat = row["id"]
    turn = con.execute("""select turn_id,status,started_at,completed_at from thread_turns
                         where thread_id=? order by rollout_ordinal desc limit 1""", (chat,)).fetchone()
    if not turn:
        return None
    public = con.execute("""select item_type,created_at_ms,rollout_ordinal,
        case when item_type='userMessage' then json_extract(item_json,'$.content')
             else json_extract(item_json,'$.text') end as body,
        json_extract(item_json,'$.phase') as phase from thread_items
        where thread_id=? and item_type in ('agentMessage','userMessage')
        order by rollout_ordinal desc limit 8""", (chat,))
    messages = []
    for r in reversed(list(public)):
        is_user = r["item_type"] == "userMessage"
        body = _user_text(r["body"]) if is_user else r["body"]
        if body:
            messages.append(dict(role="user" if is_user else "assistant", phase=r["phase"],
                                 at=_iso(r["created_at_ms"], 1000), text=_snippet(body),
                                 ordinal=r["rollout_ordinal"]))
    # Only explicitly public activity types/fields. Never read tool arguments, output or reasoning.
    activities = con.execute("""select item_type,created_at_ms,updated_at_ordinal,rollout_ordinal,
        json_extract(item_json,'$.tool') as tool,json_extract(item_json,'$.status') as status
        from thread_items where thread_id=? and turn_id=?
        and item_type in ('commandExecution','mcpToolCall','fileChange','webSearch','subAgentActivity')
        order by updated_at_ordinal desc,rollout_ordinal desc limit 5""", (chat, turn["turn_id"]))
    activity = [dict(type=r["item_type"], tool=r["tool"], status=r["status"], at=_iso(r["created_at_ms"], 1000),
                     ordinal=r["rollout_ordinal"], updated_ordinal=r["updated_at_ordinal"]) for r in activities]
    return dict(row, status=turn["status"], turn=dict(id=turn["turn_id"], started=_iso(turn["started_at"]),
                completed=_iso(turn["completed_at"])), messages=messages, activity=activity, evidence="thread_history")


def _legacy(row, path):
    """Bound local I/O; only rollout public event payloads are projected."""
    messages, state, turn = deque(maxlen=8), "unknown", {}
    resolved = path.resolve()
    if not resolved.is_relative_to(_home() / "sessions") and not resolved.is_relative_to(_home() / "archived_sessions"):
        raise RuntimeError("Codex rollout 路径超出本机会话目录")
    with resolved.open("rb") as f:
        size = f.seek(0, 2)
        offset = max(0, size - 4 * 1024 * 1024)
        f.seek(offset)
        if offset:
            f.readline()
        for line in f:
            try:
                obj = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if obj.get("type") != "event_msg":
                continue
            payload = obj.get("payload") or {}
            kind = payload.get("type")
            if kind in ("task_started", "task_complete", "turn_aborted"):
                state = {"task_started": "inProgress", "task_complete": "completed", "turn_aborted": "interrupted"}[kind]
                turn = {"id": payload.get("turn_id"), "at": obj.get("timestamp")}
            if kind in ("agent_message", "user_message"):
                body = payload.get("message")
                if isinstance(body, str):
                    messages.append(dict(role="user" if kind == "user_message" else "assistant",
                                         text=_snippet(body), at=obj.get("timestamp")))
    return dict(row, status=state, turn=turn, messages=list(messages), activity=[], evidence="legacy_rollout_tail")


def _queued_count(chat):
    queue = _db("queue", required=False)
    if not queue:
        return 0
    with closing(_connect(queue)) as con:
        return con.execute("select count(*) from queued_items where thread_id=?", (chat,)).fetchone()[0]


def read_session(row):
    with closing(_connect(_db("state"))) as con:
        selected = con.execute("select rollout_path from threads where archived=0 and id=?", (row["id"],)).fetchone()
    if not selected:
        raise ValueError("Codex 会话不存在或已归档")
    row = dict(row, queued_count=_queued_count(row["id"]))
    history = _db("thread_history", required=False)
    if history:
        with closing(_connect(history)) as con:
            projected = _paginated(con, row)
            if projected is not None:
                return projected
    return _legacy(row, Path(selected["rollout_path"]))


def _user_cursor(chat):
    path = _db("thread_history", required=False)
    if not path:
        return None
    with closing(_connect(path)) as con:
        return con.execute("""select coalesce(max(rollout_ordinal),-1) from thread_items
            where thread_id=? and item_type='userMessage'""", (chat,)).fetchone()[0]


def _observed(chat, cursor, message):
    if cursor is None:
        return False
    with closing(_connect(_db("thread_history"))) as con:
        rows = con.execute("""select json_extract(item_json,'$.content') from thread_items
            where thread_id=? and item_type='userMessage' and rollout_ordinal>?""", (chat,cursor))
        return any(_user_text(r[0]) == message for r in rows)


def _cli():
    cli = shutil.which("codex")
    if not cli:
        # GUI-launched AGY may lack the terminal’s PATH on macOS.
        bundled = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")
        if not bundled.is_file() or not os.access(bundled, os.X_OK):
            raise RuntimeError("PATH 与本机 ChatGPT 安装目录均未找到 codex")
        cli = str(bundled)
    return cli


def send(row, message):
    """Exactly one queue invocation; a warning or an ambiguous transport never triggers replay."""
    chat = str(uuid.UUID(row["id"]))
    if not message.strip():
        raise ValueError("空消息")
    cli = _cli()
    receipt = dict(source="codex", id=chat, state="unknown", delivery_verified=False, warning=None)
    cursor = _user_cursor(chat)
    with closing(_connect(_db("state"))) as con:
        if not con.execute("select 1 from threads where id=? and archived=0", (chat,)).fetchone():
            raise ValueError("目标会话不存在或已归档，未发送")
    try:
        # Single argv values preserve arbitrary message text, including a leading dash and newlines.
        proc = subprocess.run([cli, "queue", "--thread", chat, "--message=" + message, "--resume"],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45)
    except subprocess.TimeoutExpired:
        receipt["warning"] = "CLI 等待超时，入队结果未知；先查原会话，勿重发"
        return receipt
    receipt["exit_code"] = proc.returncode
    if proc.returncode == 0:
        receipt["state"] = "queued"
    diagnostics = (proc.stderr or "").strip()
    if not diagnostics and proc.returncode:
        diagnostics = (proc.stdout or "").strip()
    # Explicit warnings may be printed to stdout even if queue insertion succeeds.
    if proc.returncode == 0:
        stdout_warnings = [line for line in proc.stdout.splitlines() if "warn" in line.lower()]
        diagnostics = "\n".join(filter(None, (diagnostics, "\n".join(stdout_warnings))))
    receipt["warning"] = diagnostics.replace(message, "[message]")[-600:] or None
    try:
        receipt["delivery_verified"] = _observed(chat, cursor, message)
    except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
        receipt["readback_error"] = type(exc).__name__
    if receipt["delivery_verified"]:
        receipt["state"] = "observed_in_thread"
    return receipt


def _idle_cli_directory(row):
    """Positive provenance, idle-turn and no queued input/active writer checks BEFORE a direct send."""
    chat = str(uuid.UUID(row["id"]))
    with closing(_connect(_db("state"))) as con:
        info = con.execute("""select source,originator,cwd,rollout_path from threads
                            where id=? and archived=0""", (chat,)).fetchone()
    if not info or info["source"] not in ("exec", "cli"):
        raise ValueError("直接续聊仅适用于明确属于 CLI 的现有会话")
    owner = info["originator"]
    if not owner:
        path = Path(info["rollout_path"]).resolve()
        if not path.is_relative_to(_home() / "sessions"):
            raise ValueError("缺少可信的 CLI 会话来源")
        with path.open("rb") as f:
            raw = f.readline(2 * 1024 * 1024)
        meta = json.loads(raw)
        payload = meta.get("payload", {})
        if meta.get("type") != "session_meta" or payload.get("id") != chat:
            raise ValueError("无法确认 rollout 属于指定会话")
        owner = payload.get("originator")
    if owner not in ("codex_exec", "codex_cli_rs", "codex_cli"):
        raise ValueError("来源未确认为独立 Codex CLI，不接管桌面所有者的会话")
    snapshot = read_session(row)
    if snapshot["status"] not in ("completed", "interrupted", "failed"):
        raise ValueError("最近一轮未明确结束，不启动第二个执行者")
    if snapshot["queued_count"]:
        raise ValueError("目标有待处理的原生队列消息，不再直接发送")
    lock = _home() / "thread-writer-locks" / (chat + ".lock")
    if lock.exists():
        # The lock file may persist after exit. Inspect open handles, never remove or acquire its lock.
        lsof = shutil.which("lsof") or "/usr/sbin/lsof"
        handles = subprocess.run([lsof, "-t", str(lock)], capture_output=True, timeout=5)
        if handles.returncode != 1 or handles.stderr or handles.stdout:
            raise ValueError("线程写锁仍被占用或无法验证，不启动第二个执行者")
    cwd = Path(info["cwd"]).resolve(strict=True)
    if not cwd.is_dir():
        raise ValueError("原会话工作区不可用")
    return cwd


def resume_idle_cli(row, message, work=False):
    """Explicit alternative to queue, never an automatic fallback. Wait for the same thread's reply."""
    chat = str(uuid.UUID(row["id"]))
    if not message.strip():
        raise ValueError("空消息")
    lock_dir = Path.home() / ".cache" / "agy-codex-bridge"
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (lock_dir / ("codex-" + chat + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("已有桥接进程在续聊此 Codex 会话")
        return _resume_locked(row, chat, message, work)


def _resume_locked(row, chat, message, work):
    directory = _idle_cli_directory(row)
    args = [_cli(), "exec", "--sandbox", "workspace-write" if work else "read-only",
            "resume", "--skip-git-repo-check", "--json", chat, "-"]
    observed_id, completed, answer = None, False, None
    env = os.environ.copy()
    for key in ("CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "CODEX_THREAD_ID"):
        env.pop(key, None)
    with subprocess.Popen(args, cwd=directory, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace") as process:
        try:
            process.stdin.write(message)
            process.stdin.close()
            for line in process.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if kind == "thread.started":
                    observed_id = event.get("thread_id")
                    if observed_id != chat:
                        process.terminate()
                        break
                if kind == "turn.completed":
                    completed = True
                item = event.get("item") or {}
                if kind == "item.completed" and item.get("type") == "agent_message":
                    answer = item.get("text")
            code = process.wait()
        except BaseException:
            if process.poll() is None:
                process.terminate()
            raise
    ok = bool(code == 0 and observed_id == chat and completed and answer)
    return dict(source="codex", id=chat, state="answered" if ok else "unknown", delivery_verified=ok,
                reply=answer if ok else None, exit_code=code,
                warning=None if ok else "未核实原会话本轮最终答复；请回读后判断，勿自动重发")
