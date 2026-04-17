"""Observe pi worker sessions by crawling tmux + pi session JSONL files.

No pi-side cooperation required. For each wts-* tmux session we find, we
look up the matching pi session directory (by cwd) and synthesize a
workgraph SessionSnapshot. The supervisor can then list and follow these
pi workers exactly like Hermes-published ones.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import re

from hermes_cli.workgraph import (
    SessionSnapshot,
    _now_iso,
    _safe_session_id,
    age,
    append_artifact,
    current_git_branch,
)


PI_SESSIONS_ROOT = Path.home() / ".pi" / "agent" / "sessions"

TMUX_SOCKETS = ("vm", None)  # try `-L vm` first, then default


def _run(cmd: list[str], timeout: float = 3.0) -> str | None:
    try:
        out = subprocess.check_output(
            cmd, stderr=subprocess.DEVNULL, text=True, timeout=timeout
        )
        return out.strip() or None
    except Exception:
        return None


def _tmux_base(socket: str | None) -> list[str]:
    return ["tmux", "-L", socket] if socket else ["tmux"]


def list_wts_sessions() -> list[tuple[str, str | None]]:
    """Return [(session_name, socket)] for every wts-* session we can find."""
    found: dict[str, str | None] = {}
    for socket in TMUX_SOCKETS:
        out = _run(_tmux_base(socket) + ["list-sessions", "-F", "#S"])
        if not out:
            continue
        for line in out.splitlines():
            name = line.strip()
            if name.startswith("wts-") and name not in found:
                found[name] = socket
    return list(found.items())


def get_pane_cwd(session: str, socket: str | None) -> str | None:
    return _run(
        _tmux_base(socket)
        + ["display-message", "-p", "-t", session, "#{pane_current_path}"]
    )


def cwd_to_pi_session_dir(cwd: str) -> Path:
    # pi uses  --<cwd-with-slashes-as-dashes>--  under ~/.pi/agent/sessions/
    slug = cwd.replace("/", "-")
    return PI_SESSIONS_ROOT / f"-{slug}--"


def newest_pi_session_file(cwd: str) -> Path | None:
    d = cwd_to_pi_session_dir(cwd)
    if not d.exists():
        return None
    candidates = [p for p in d.glob("*.jsonl") if p.is_file()]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def _first_text_block(content) -> str | None:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    for block in content:
        if (
            isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ):
            return block["text"]
    return None


def _tail_last_assistant_text(session_file: Path, max_bytes: int = 200_000) -> tuple[str | None, float | None]:
    """Best-effort tail read to find the most recent assistant text and mtime."""
    try:
        size = session_file.stat().st_size
        with session_file.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                f.readline()  # discard partial line
            data = f.read().decode("utf-8", errors="replace")
    except Exception:
        return None, None

    last_assistant: str | None = None
    for raw in data.splitlines():
        if not raw.strip():
            continue
        try:
            entry = json.loads(raw)
        except Exception:
            continue
        if entry.get("type") != "message":
            continue
        msg = entry.get("message") or {}
        if msg.get("role") == "assistant":
            text = _first_text_block(msg.get("content"))
            if text:
                last_assistant = text

    try:
        mtime = session_file.stat().st_mtime
    except Exception:
        mtime = None
    return last_assistant, mtime


_PR_URL_RE = re.compile(r"https?://github\.com/[^\s)]+/pull/\d+")


def extract_pr_urls(text: str | None) -> list[str]:
    if not text:
        return []
    return list(dict.fromkeys(_PR_URL_RE.findall(text)))


def git_dirty_files(cwd: str, limit: int = 20) -> list[str]:
    try:
        out = subprocess.check_output(
            ["git", "-C", cwd, "status", "--porcelain"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
        )
    except Exception:
        return []
    files: list[str] = []
    for line in out.splitlines():
        # porcelain format: XY <path>  (rename lines "XY old -> new")
        line = line.rstrip("\n")
        if len(line) < 4:
            continue
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ")[-1]
        path = path.strip().strip('"')
        if path:
            files.append(path)
        if len(files) >= limit:
            break
    return files


def _derive_status_from_mtime(mtime: float | None) -> str:
    if mtime is None:
        return "waiting"
    delta_min = (datetime.now().timestamp() - mtime) / 60.0
    if delta_min < 2:
        return "working"
    if delta_min < 30:
        return "waiting"
    if delta_min < 24 * 60:
        return "waiting"
    return "dead"


def crawl_pi_snapshots() -> list[SessionSnapshot]:
    """Synthesize workgraph snapshots for wts-* pi worker sessions."""
    from hermes_cli.workgraph import SessionIntent

    results: list[SessionSnapshot] = []
    for session_name, socket in list_wts_sessions():
        cwd = get_pane_cwd(session_name, socket) or ""
        if not cwd:
            continue
        jsonl = newest_pi_session_file(cwd)
        last_text: str | None = None
        mtime: float | None = None
        if jsonl is not None:
            last_text, mtime = _tail_last_assistant_text(jsonl)

        status = _derive_status_from_mtime(mtime)
        last_progress = None
        if last_text:
            last_progress = " ".join(last_text.split())[:200]

        session_id = _safe_session_id(session_name)

        # Infer touches from git-dirty files (best-effort)
        dirty = git_dirty_files(cwd)
        intent = SessionIntent(touches=dirty) if dirty else SessionIntent()

        snapshot = SessionSnapshot(
            id=session_id,
            tmuxSession=session_name,
            title=session_name,
            cwd=cwd,
            repo=Path(cwd).name or cwd,
            branch=current_git_branch(cwd),
            task=None,
            status=status,
            lastProgress=last_progress,
            blockedReason=None,
            sessionFile=str(jsonl) if jsonl else None,
            hermesSessionId=None,
            source="pi",
            intent=intent,
            updatedAt=datetime.fromtimestamp(mtime).astimezone().isoformat() if mtime else _now_iso(),
        )
        results.append(snapshot)

        # Best-effort artifact detection (deduped via dedupe_key).
        try:
            # PR URLs in last-assistant text
            for url in extract_pr_urls(last_text):
                append_artifact(
                    session_id,
                    kind="pr",
                    summary="PR detected in session output",
                    payload={"url": url},
                    dedupe_key=f"pr:{url}",
                )
            # Rolled-up current dirty files (one artifact per crawl when list changes)
            if dirty:
                fingerprint = "|".join(dirty)
                append_artifact(
                    session_id,
                    kind="files",
                    summary=f"{len(dirty)} dirty files",
                    payload={"paths": dirty},
                    dedupe_key=f"files:{fingerprint}",
                )
        except Exception:
            pass

    return results


def merge_snapshots(
    published: list[SessionSnapshot], crawled: list[SessionSnapshot]
) -> list[SessionSnapshot]:
    """Merge published (Hermes) and crawled (pi) snapshots, preferring published."""
    by_id: dict[str, SessionSnapshot] = {s.id: s for s in crawled}
    for s in published:
        # Published wins, but enrich missing sessionFile from crawled if absent.
        existing = by_id.get(s.id)
        if existing and not s.sessionFile and existing.sessionFile:
            s = replace(s, sessionFile=existing.sessionFile)
        by_id[s.id] = s
    return list(by_id.values())
