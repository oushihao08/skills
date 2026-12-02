"""Read-only AGY session adapter for the bridge. list_sessions discovers; read_session snapshots.

Summary metadata is the application's projection. Visible text and tool names are read from
known trajectory fields; search-index text is a lagging fallback. No outbound calls.
"""
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from uuid import UUID

STORES = {"agy-desktop": "antigravity", "agy-cli": "antigravity-cli"}
COLUMNS = ("conversation_id AS id, title, status, last_modified_time AS updated, "
           "project_id, step_count, last_user_input_step_index AS last_user_step")
TEXT_LIMIT = 1800


def base(source):
    return Path.home() / ".gemini" / STORES[source]


@contextmanager
def reading(path):
    """Prefer a consistent SQLite read transaction including WAL. Never create a missing DB."""
    uri = path.as_uri()
    db = sqlite3.connect(uri + "?mode=ro", uri=True, timeout=2)
    try:
        try:
            db.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except sqlite3.OperationalError as exc:
            # Some read-only access policies reject WAL setup on fully checkpointed files.
            # An immutable snapshot is safe only while the main file and WAL remain unchanged.
            if "unable to open database file" not in str(exc):
                raise
            db.close()
            wal = Path(str(path) + "-wal")
            if wal.exists() and wal.stat().st_size:
                raise
            st = path.stat()
            db = sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True)
            db.row_factory = sqlite3.Row
            yield db
            now = path.stat()
            if ((wal.exists() and wal.stat().st_size) or
                    (now.st_ino, now.st_size, now.st_mtime_ns) !=
                    (st.st_ino, st.st_size, st.st_mtime_ns)):
                raise RuntimeError("AGY store changed during checkpoint-only read; read again")
            return
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        yield db
    finally:
        db.close()


def list_sessions(query="", limit=20, source=None):
    if limit < 1:
        raise ValueError("limit must be positive")
    rows = []
    available = False
    key = query.casefold()
    for store in ([source] if source else STORES):
        path = base(store) / "conversation_summaries.db"
        if not path.is_file():
            continue
        available = True
        with reading(path) as db:
            records = db.execute(
                f"SELECT {COLUMNS} FROM conversation_summaries "
                "WHERE instr(lower(conversation_id),lower(?)) OR instr(lower(title),lower(?)) OR ?='' "
                "ORDER BY (conversation_id=? OR title=?) DESC, last_modified_time DESC",
                (query, query, query, query, query))
            kept = 0
            for row in records:
                item = dict(row, source=store)
                session_id = str(UUID(item["id"]))
                def owns_trajectory(candidate):
                    folder = base(candidate) / "conversations"
                    return any((folder / (session_id + ext)).is_file() for ext in (".db", ".pb"))
                # Both apps may carry a synchronized summary for the same UUID. A shadow
                # with no local conversation file cannot receive original-session messages.
                if not owns_trajectory(store) and any(owns_trajectory(other) for other in STORES if other != store):
                    continue
                rows.append(item)
                kept += 1
                if kept >= limit:
                    break
    if not available:
        raise FileNotFoundError("no local AGY summary database")
    rows.sort(key=lambda r: (key in (r["id"].casefold(), r["title"].casefold()), r["updated"]),
              reverse=True)
    return rows[:limit]


def _fields(data):
    """Walk wire fields without decoding free text or nested blobs unless explicitly selected."""
    view = memoryview(data)
    offset = 0

    def varint():
        nonlocal offset
        number = 0
        for shift in range(0, 70, 7):
            if offset >= len(view):
                break
            value = view[offset]
            offset += 1
            number |= (value & 127) << shift
            if value < 128:
                return number
        raise ValueError("invalid varint")

    while offset < len(view):
        field, wire = divmod(varint(), 8)
        if not field:
            raise ValueError("invalid protobuf tag")
        if wire == 0:
            yield field, varint()
            continue
        if wire == 2:
            length = varint()
        elif wire in (1, 5):
            length = 8 if wire == 1 else 4
        else:
            raise ValueError("unknown protobuf field type")
        end = offset + length
        if end > len(view):
            raise ValueError("truncated protobuf field")
        if wire == 2:
            yield field, view[offset:end]
        offset = end


def _field(data, tag):
    return next((v for k, v in _fields(data) if k == tag and isinstance(v, memoryview)), None)


def _snippet(idx, raw, source):
    value = bytes(raw).decode("utf-8")
    if not value.strip():
        return None
    return {"step": idx, "text": value[:TEXT_LIMIT], "truncated": len(value) > TEXT_LIMIT,
            "sha256": sha256(bytes(raw)).hexdigest(), "evidence": source}


def _latest_visible(db, kind, wrapper, text_field):
    for row in db.execute(
            "SELECT idx,step_format,CASE WHEN length(step_payload)<=4194304 THEN step_payload END "
            "FROM steps WHERE step_type=? ORDER BY idx DESC LIMIT 48", (kind,)):
        idx, fmt, data = row
        if fmt != 0 or data is None:
            continue
        inner = _field(data, wrapper)
        if inner is not None:
            raw = _field(inner, text_field)
            if raw is not None:
                message = _snippet(idx, raw, "trajectory")
                if message:
                    return message
    return None


def _tool_activity(db, snapshot):
    for idx, fmt, metadata in db.execute(
            "SELECT idx, step_format, CASE WHEN length(metadata)<=1048576 THEN metadata END "
            "FROM steps WHERE step_type=132 ORDER BY idx DESC LIMIT 32"):
        if fmt != 0 or metadata is None:
            continue
        call = _field(metadata, 4)
        if call is None:
            continue
        tag = _field(call, 2)
        if tag is None or len(tag) > 120:
            continue
        name = bytes(tag).decode("utf-8")
        if not re.fullmatch(r"[A-Za-z0-9_.:/-]+", name):
            continue
        if snapshot["latest_tool"] is None:
            snapshot["latest_tool"] = {"step": idx, "name": name}
        if name == "update_focus":
            args = _field(call, 3)
            if args is not None and len(args) <= 8192:
                obj = json.loads(bytes(args))
                if isinstance(obj, dict) and isinstance(obj.get("focus"), str):
                    snapshot["focus"] = {"step": idx, "text": obj["focus"][:400]}
            break


def _index_fallback(db, snapshot):
    rows = db.execute(
        "SELECT chunk_last_step,user_step_byte_offsets,cast(user_body AS blob),"
        "agent_step_byte_offsets,cast(agent_body AS blob) FROM conversations_fts "
        "WHERE conversation_id=? ORDER BY cast(chunk_index AS integer) DESC LIMIT 4",
        (snapshot["id"],))
    for last, uo, ub, ao, ab in rows:
        if snapshot["index_last_step"] is None:
            snapshot["index_last_step"] = last
        for key, offsets, body in (("latest_user", uo, ub), ("latest_assistant", ao, ab)):
            if snapshot[key] or not offsets or not body:
                continue
            end = len(body)
            for idx, start in reversed(json.loads(offsets)):
                if not (isinstance(start, int) and 0 <= start <= end):
                    raise ValueError("invalid FTS byte offsets")
                raw = body[start:end].removesuffix(b"\n")
                end = start
                value = _snippet(idx, raw, "search_index")
                if value:
                    snapshot[key] = value
                    break
        if snapshot["latest_user"] and snapshot["latest_assistant"]:
            break


def read_session(row):
    source, session_id = row["source"], str(UUID(row["id"]))
    root = base(source)
    with reading(root / "conversation_summaries.db") as summary:
        found = summary.execute(f"SELECT {COLUMNS} FROM conversation_summaries WHERE conversation_id=?",
                                (session_id,)).fetchone()
        if not found:
            raise LookupError("selected AGY session no longer present in this store")
        snapshot = dict(found, source=source, last_step=None, latest_user=None, latest_assistant=None,
                        latest_tool=None, focus=None, index_last_step=None, notes=[])
        path = root / "conversations" / (session_id + ".db")
        if path.is_file():
            try:
                with reading(path) as db:
                    snapshot["last_step"] = db.execute("SELECT max(idx) FROM steps").fetchone()[0]
                    # 14/19/2 = user message, 15/20/1 = visible assistant response. Other
                    # fields can contain internal reasoning or tools and must stay opaque.
                    snapshot["latest_user"] = _latest_visible(db, 14, 19, 2)
                    snapshot["latest_assistant"] = _latest_visible(db, 15, 20, 1)
                    _tool_activity(db, snapshot)
            except (sqlite3.Error, ValueError, OSError) as exc:
                snapshot["notes"].append("trajectory unavailable or unsupported: " + type(exc).__name__)
        else:
            snapshot["notes"].append("trajectory DB unavailable")
        if not snapshot["latest_user"] or not snapshot["latest_assistant"]:
            try:
                _index_fallback(summary, snapshot)
            except (sqlite3.Error, ValueError, TypeError) as exc:
                snapshot["notes"].append("search index unavailable or unsupported: " + type(exc).__name__)
        if not snapshot["latest_assistant"]:
            snapshot["notes"].append("no public assistant text found in recent trajectory/index")
        return snapshot
