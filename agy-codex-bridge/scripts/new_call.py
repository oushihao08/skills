"""Start a fresh local CLI conversation and emit only its ID and final public reply."""
import json
import os
from pathlib import Path
import shutil
import subprocess


def call(provider, message, cwd, work, emit):
    directory = Path(cwd).expanduser().resolve(strict=True)
    if not directory.is_dir():
        raise ValueError("cwd must be a directory")
    command = shutil.which(provider)
    if not command and provider == "codex":
        bundled = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")
        command = str(bundled) if os.access(bundled, os.X_OK) else None
    if not command:
        raise ValueError(f"{provider} CLI unavailable")
    if provider == "codex":
        args = [command, "exec", "--skip-git-repo-check", "--json", "--sandbox",
                "workspace-write" if work else "read-only", "-"]
        payload = message
    else:
        args = [command, "--mode", "accept-edits" if work else "plan", "--input-format",
                "stream-json", "--output-format", "stream-json", "--print="]
        payload = json.dumps({"event": "user", "message": {"content": message}})
    session_id, answer, complete = None, None, False
    native_status = None
    env = os.environ.copy()
    if provider == "codex":
        # New CLI session has its own identity, even when launched from a desktop agent shell.
        env.pop("CODEX_INTERNAL_ORIGINATOR_OVERRIDE", None)
        env.pop("CODEX_THREAD_ID", None)
    # Consume stdout incrementally. Never mirror tool output, reasoning or full provider diagnostics.
    with subprocess.Popen(args, cwd=directory, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env,
                          stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace") as proc:
        try:
            proc.stdin.write(payload + "\n")
            proc.stdin.close()
            for line in proc.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                result = event.get("result") if isinstance(event.get("result"), dict) else {}
                kind = event.get("type") or event.get("event")
                item = event.get("item") if isinstance(event.get("item"), dict) else {}
                incoming = event.get("thread_id") if kind == "thread.started" else None
                if provider == "agy":
                    incoming = event.get("conversation_id") or result.get("conversation_id")
                if incoming and not session_id:
                    session_id = incoming
                    emit({"state": "started", "source": provider, "id": session_id})
                if kind == "item.completed" and item.get("type") == "agent_message":
                    answer = item.get("text")
                elif kind == "turn.completed":
                    complete = True
                elif kind == "result":
                    answer = result.get("response")
                    native_status = result.get("status")
                    complete = native_status == "SUCCESS"
            rc = proc.wait()
        except BaseException:
            if proc.poll() is None:
                proc.terminate()
            raise
    ok = bool(rc == 0 and complete and session_id and answer)
    emit({"state": "answered" if ok else "unconfirmed", "source": provider, "id": session_id,
          "reply": answer if ok else None, "exit_code": rc, "native_status": native_status})
    return 0 if ok else 1
