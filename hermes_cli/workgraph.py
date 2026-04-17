from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
import json
import os
import re
import subprocess

from hermes_constants import get_hermes_home


WORKGRAPH_ROOT = get_hermes_home().parent / "agent" / "workgraph"

# Default repo for demands that don't specify one. Override via env var.
# Workers spawn into a worktree of this repo (`$CODE_DIR/<repo>-<slug>`).
# Override per-demand with the `repo` field at creation time, or via the
# --repo flag on /wg-demand add, /wg-demand split, and /wg-decompose.
DEFAULT_REPO = os.environ.get("HERMES_DEFAULT_REPO", "shoreline")


def resolve_repo(record: dict | None, *, fallback: str | None = None) -> str:
    """Resolve a demand's target repo, with backfill for legacy records.

    Older demands were created before the `repo` field existed; treat them
    as the configured default rather than rejecting them.
    """
    if not record:
        return fallback or DEFAULT_REPO
    return record.get("repo") or fallback or DEFAULT_REPO
SESSIONS_DIR = WORKGRAPH_ROOT / "sessions"
REQUESTS_DIR = WORKGRAPH_ROOT / "requests"
ARTIFACTS_DIR = WORKGRAPH_ROOT / "artifacts"
DEMANDS_DIR = WORKGRAPH_ROOT / "demands"
SWARM_STATE_PATH = WORKGRAPH_ROOT / "swarm.json"


@dataclass
class SessionIntent:
    goal: str | None = None
    plan: list[str] = field(default_factory=list)
    produces: list[str] = field(default_factory=list)
    touches: list[str] = field(default_factory=list)
    needs: list[str] = field(default_factory=list)
    doneWhen: str | None = None

    @classmethod
    def from_dict(cls, data: dict | None) -> "SessionIntent":
        data = data or {}
        return cls(
            goal=data.get("goal") or None,
            plan=list(data.get("plan") or []),
            produces=list(data.get("produces") or []),
            touches=list(data.get("touches") or []),
            needs=list(data.get("needs") or []),
            doneWhen=data.get("doneWhen") or None,
        )

    def is_empty(self) -> bool:
        return not (self.goal or self.plan or self.produces or self.touches or self.needs or self.doneWhen)


@dataclass
class SessionSnapshot:
    id: str
    tmuxSession: str
    title: str
    cwd: str
    repo: str
    branch: str | None = None
    task: str | None = None
    status: str = "waiting"
    lastProgress: str | None = None
    blockedReason: str | None = None
    sessionFile: str | None = None
    hermesSessionId: str | None = None
    source: str = "hermes"
    intent: SessionIntent = field(default_factory=SessionIntent)
    claim: str | None = None
    updatedAt: str = ""


@dataclass
class SessionContextPreview:
    sessionFile: str
    user: list[str]
    assistant: list[str]
    toolResults: list[str]


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat()


def _safe_session_id(name: str | None) -> str:
    raw = (name or "unknown").strip()
    cleaned = []
    for ch in raw:
        cleaned.append(ch if (ch.isalnum() or ch in '._-') else '-')
    result = ''.join(cleaned).strip('-')
    return result or 'unknown'


def current_tmux_session() -> str | None:
    try:
        return subprocess.check_output(
            ['tmux', 'display-message', '-p', '#S'],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
        ).strip() or None
    except Exception:
        return None


def current_git_branch(cwd: str) -> str | None:
    try:
        return subprocess.check_output(
            ['git', '-C', cwd, 'rev-parse', '--abbrev-ref', 'HEAD'],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
        ).strip() or None
    except Exception:
        return None


def _snapshot_path(session_id: str) -> Path:
    return SESSIONS_DIR / f"{_safe_session_id(session_id)}.json"


def _snapshot_to_dict(snapshot: SessionSnapshot) -> dict:
    d = asdict(snapshot)
    return d


def write_snapshot(snapshot: SessionSnapshot) -> None:
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    path = _snapshot_path(snapshot.id)
    tmp = path.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(_snapshot_to_dict(snapshot), indent=2) + "\n", encoding='utf-8')
    tmp.replace(path)


def read_snapshot(session_id: str) -> SessionSnapshot | None:
    path = _snapshot_path(session_id)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    data.setdefault("source", "wts" if str(data.get("tmuxSession", "")).startswith("wts-") else "hermes")
    intent = SessionIntent.from_dict(data.get("intent"))
    fields_by_name = SessionSnapshot.__dataclass_fields__
    scrubbed = {k: v for k, v in data.items() if k in fields_by_name and k != "intent"}
    return SessionSnapshot(intent=intent, **scrubbed)


def publish_cli_snapshot(
    *,
    session_id: str | None,
    title: str,
    task: str | None,
    status: str,
    last_progress: str | None,
    blocked_reason: str | None,
    cwd: str,
    intent: SessionIntent | None = None,
) -> SessionSnapshot:
    tmux_session = current_tmux_session() or f"hermes-{session_id or 'session'}"
    source = "wts" if tmux_session.startswith("wts-") else "hermes"
    existing = read_snapshot(_safe_session_id(tmux_session))
    if intent is None:
        intent = existing.intent if existing else SessionIntent()
    claim = existing.claim if existing else None
    snapshot = SessionSnapshot(
        id=_safe_session_id(tmux_session),
        tmuxSession=tmux_session,
        title=title or tmux_session,
        cwd=cwd,
        repo=Path(cwd).name or cwd,
        branch=current_git_branch(cwd),
        task=task,
        status=status,
        lastProgress=last_progress,
        blockedReason=blocked_reason,
        hermesSessionId=session_id,
        source=source,
        intent=intent,
        claim=claim,
        updatedAt=_now_iso(),
    )
    write_snapshot(snapshot)
    return snapshot


def _copy_snapshot(s: SessionSnapshot, **overrides) -> SessionSnapshot:
    base = dict(
        id=s.id,
        tmuxSession=s.tmuxSession,
        title=s.title,
        cwd=s.cwd,
        repo=s.repo,
        branch=s.branch,
        task=s.task,
        status=s.status,
        lastProgress=s.lastProgress,
        blockedReason=s.blockedReason,
        sessionFile=s.sessionFile,
        hermesSessionId=s.hermesSessionId,
        source=s.source,
        intent=s.intent,
        claim=s.claim,
        updatedAt=_now_iso(),
    )
    base.update(overrides)
    return SessionSnapshot(**base)


def update_intent(session_id: str, mutate) -> SessionSnapshot | None:
    """Load, mutate, and persist intent for a session. Returns the updated snapshot."""
    snapshot = read_snapshot(session_id)
    if snapshot is None:
        return None
    new_intent = mutate(snapshot.intent) or snapshot.intent
    updated = _copy_snapshot(snapshot, intent=new_intent)
    write_snapshot(updated)
    return updated


def set_session_claim(session_id: str, demand_id: str | None) -> SessionSnapshot | None:
    snapshot = read_snapshot(session_id)
    if snapshot is None:
        return None
    updated = _copy_snapshot(snapshot, claim=demand_id)
    write_snapshot(updated)
    return updated


def current_snapshot_id() -> str | None:
    tmux = current_tmux_session()
    if tmux:
        return _safe_session_id(tmux)
    return None


# ---------------------------------------------------------------------------
# Phase 4: lightweight supervisor requests / handoffs
# ---------------------------------------------------------------------------


def _requests_path(session_id: str) -> Path:
    return REQUESTS_DIR / f"{_safe_session_id(session_id)}.jsonl"


def append_request(target_session_id: str, *, body: str, from_id: str | None = None, type: str = "request", extra: dict | None = None) -> dict:
    REQUESTS_DIR.mkdir(parents=True, exist_ok=True)
    record = {
        "id": f"req-{int(datetime.now().timestamp() * 1000)}",
        "createdAt": _now_iso(),
        "from": from_id,
        "type": type,
        "body": body,
    }
    if extra:
        record.update(extra)
    path = _requests_path(target_session_id)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
    return record


def write_worker_request_file(cwd: str, body: str, *, from_id: str | None = None) -> Path:
    """Drop .hermes-request.txt into the worker's cwd for the agent to read."""
    path = Path(cwd) / ".hermes-request.txt"
    header = f"# From supervisor {from_id or 'hermes'} at {_now_iso()}\n"
    path.write_text(header + body.rstrip() + "\n", encoding="utf-8")
    return path


def nudge_tmux_pane(session_name: str, message: str, *, socket: str | None = "vm") -> bool:
    """Best-effort one-line nudge into a tmux pane (no prose execution risk)."""
    import subprocess

    base = ["tmux", "-L", socket] if socket else ["tmux"]
    for sock_args in (["-L", "vm"], []):
        cmd = ["tmux", *sock_args, "send-keys", "-t", session_name, message, "Enter"]
        try:
            subprocess.check_call(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
            return True
        except Exception:
            continue
    return False


# ---------------------------------------------------------------------------
# Phase 4 (promoted): demands / claims
# ---------------------------------------------------------------------------


def _demand_path(demand_id: str) -> Path:
    return DEMANDS_DIR / f"{_safe_session_id(demand_id)}.json"


def create_demand(
    *,
    brief: str,
    from_id: str | None = None,
    tags: list[str] | None = None,
    notes: str | None = None,
    parent_id: str | None = None,
    depends_on: list[str] | None = None,
    repo: str | None = None,
) -> dict:
    DEMANDS_DIR.mkdir(parents=True, exist_ok=True)
    now = _now_iso()
    # Unique id even when called rapidly in a loop.
    # Millisecond precision collides when splits happen in the same tick,
    # which previously caused demands to overwrite each other and to end
    # up depending on themselves. Use ns + filesystem-collision retry.
    import time as _time
    for _ in range(1000):
        demand_id = f"D-{_time.time_ns()}"
        if not _demand_path(demand_id).exists():
            break
    else:
        raise RuntimeError("could not allocate a unique demand id after 1000 tries")
    # Resolve target repo: explicit arg > default env > hardcoded default.
    target_repo = (repo or DEFAULT_REPO).strip()
    record = {
        "id": demand_id,
        "brief": brief.strip(),
        "createdBy": from_id,
        "createdAt": now,
        "updatedAt": now,
        "tags": list(tags or []),
        "notes": notes,
        "repo": target_repo,
        "status": "open",
        "parentId": parent_id,
        "dependsOn": list(depends_on or []),
        "claimedBy": None,
        "claimedAt": None,
        "resolvedBy": None,
        "resolvedAt": None,
        "resolution": None,
    }
    path = _demand_path(demand_id)
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return record


def read_demand(demand_id: str) -> dict | None:
    path = _demand_path(demand_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def list_demands() -> list[dict]:
    if not DEMANDS_DIR.exists():
        return []
    out: list[dict] = []
    for p in sorted(DEMANDS_DIR.glob("*.json")):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            continue
    # newest first
    out.sort(key=lambda d: d.get("createdAt", ""), reverse=True)
    return out


def _write_demand(record: dict) -> None:
    DEMANDS_DIR.mkdir(parents=True, exist_ok=True)
    path = _demand_path(record["id"])
    record["updatedAt"] = _now_iso()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def claim_demand(demand_id: str, *, claimed_by: str, force: bool = False) -> dict:
    record = read_demand(demand_id)
    if not record:
        raise KeyError(f"demand not found: {demand_id}")
    status = record.get("status")
    existing_claimer = record.get("claimedBy") or ""
    # A "pending-*" claim is the spawner's optimistic placeholder, reserved
    # until the real worker takes over. A legitimate worker-side claim is
    # allowed to replace it without --force.
    is_pending_placeholder = (
        status == "claimed"
        and existing_claimer.startswith("pending-")
        and not claimed_by.startswith("pending-")
    )
    if status not in ("open",) and not force and not is_pending_placeholder:
        raise ValueError(
            f"demand {demand_id} is {status} (claimedBy={record.get('claimedBy')})"
        )
    record["status"] = "claimed"
    record["claimedBy"] = claimed_by
    record["claimedAt"] = _now_iso()
    _write_demand(record)
    return record


def release_demand(demand_id: str) -> dict:
    record = read_demand(demand_id)
    if not record:
        raise KeyError(f"demand not found: {demand_id}")
    record["status"] = "open"
    record["claimedBy"] = None
    record["claimedAt"] = None
    _write_demand(record)
    return record


def resolve_demand(demand_id: str, *, resolved_by: str, resolution: str | None = None) -> dict:
    record = read_demand(demand_id)
    if not record:
        raise KeyError(f"demand not found: {demand_id}")
    record["status"] = "resolved"
    record["resolvedBy"] = resolved_by
    record["resolvedAt"] = _now_iso()
    if resolution:
        record["resolution"] = resolution
    _write_demand(record)
    # Rollup: if this demand has a parent and all siblings are resolved,
    # auto-resolve the parent.
    parent_id = record.get("parentId")
    if parent_id:
        siblings = [d for d in list_demands() if d.get("parentId") == parent_id]
        all_done = all((s.get("status") or "open") == "resolved" for s in siblings)
        if siblings and all_done:
            parent = read_demand(parent_id)
            if parent and (parent.get("status") or "open") != "resolved":
                parent["status"] = "resolved"
                parent["resolvedBy"] = "workgraph:auto-rollup"
                parent["resolvedAt"] = _now_iso()
                parent["resolution"] = parent.get("resolution") or "all child demands resolved"
                _write_demand(parent)
    return record


def split_demand(
    parent_id: str,
    *,
    brief: str,
    from_id: str | None = None,
    depends_on: list[str] | None = None,
    repo: str | None = None,
) -> dict:
    """Create a child demand under an existing parent.

    Children inherit the parent's `repo` by default (so a decomposition
    stays in one repo unless you explicitly override per-child).
    """
    parent = read_demand(parent_id)
    if not parent:
        raise KeyError(f"demand not found: {parent_id}")
    return create_demand(
        brief=brief,
        from_id=from_id,
        parent_id=parent_id,
        depends_on=depends_on,
        repo=repo or resolve_repo(parent),
    )


def _deps_satisfied(demand: dict, index: dict[str, dict]) -> bool:
    for dep_id in demand.get("dependsOn") or []:
        dep = index.get(dep_id)
        if not dep:
            # unknown dep -> treat as unresolved (don't spawn)
            return False
        dep_status = dep.get("status") or "open"
        # A decomposed parent is "settled" from a dependency standpoint
        # (its children carry the real work); treat it like resolved so
        # children of siblings aren't blocked forever on the parent.
        if dep_status not in ("resolved", "decomposed"):
            return False
    return True


def mark_decomposed(
    parent_id: str,
    *,
    child_count: int,
    note: str | None = None,
) -> dict | None:
    """Mark a parent demand as a grouping node with children tracking work.

    The parent transitions to status='decomposed' and is thereafter filtered
    out of `runnable_demands`, so the swarm won't spawn a worker on it.
    Children are the real work items.

    Returns the updated record, or None if the demand doesn't exist.
    """
    record = read_demand(parent_id)
    if not record:
        return None
    record["status"] = "decomposed"
    summary = note or f"decomposed into {child_count} children"
    record["resolution"] = summary
    # Reuse `resolvedBy` to record who decomposed it (useful attribution);
    # leave `resolvedAt` unset so `resolved` queries can still distinguish.
    if not record.get("resolvedBy"):
        record["resolvedBy"] = record.get("createdBy") or "decomposer"
    _write_demand(record)
    return record


def runnable_demands(demands: list[dict] | None = None) -> list[dict]:
    """Open demands whose dependencies are all resolved."""
    pool = demands if demands is not None else list_demands()
    index = {d["id"]: d for d in pool}
    return [
        d for d in pool
        if (d.get("status") or "open") == "open"
        and _deps_satisfied(d, index)
    ]


def oldest_open_demand(demands: list[dict] | None = None) -> dict | None:
    """FIFO selector: oldest runnable demand (open + deps satisfied)."""
    runnable = runnable_demands(demands)
    if not runnable:
        return None
    runnable.sort(key=lambda d: d.get("createdAt", ""))
    return runnable[0]


def load_swarm_state() -> dict:
    if not SWARM_STATE_PATH.exists():
        return {"enabled": False, "cap": 6, "updatedAt": None}
    try:
        return json.loads(SWARM_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"enabled": False, "cap": 6, "updatedAt": None}


def save_swarm_state(state: dict) -> None:
    WORKGRAPH_ROOT.mkdir(parents=True, exist_ok=True)
    state = dict(state)
    state["updatedAt"] = _now_iso()
    SWARM_STATE_PATH.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Swarm fleet tracking
#
# `count_live_wts_sessions` used to count ALL `wts-*` tmux sessions against
# the swarm cap, which meant human-driven `wts new` sessions (e.g.
# wts-PR-1961) saturated the cap and blocked the swarm from spawning.
#
# Fix: maintain a set of workgraph-spawned worker names in swarm.json. The
# swarm's fleet count is the intersection of this set with the currently-
# live tmux sessions. Human workers no longer count. Legacy swarm-spawned
# workers that predate this change aren't tracked — they undercount until
# they're torn down, which is fine (fail-open, not fail-closed).
# ---------------------------------------------------------------------------


def register_spawned_worker(session_name: str) -> None:
    """Add `wts-<slug>` to the tracked set of workgraph-spawned workers."""
    state = load_swarm_state()
    tracked = set(state.get("spawned") or [])
    tracked.add(session_name)
    state["spawned"] = sorted(tracked)
    save_swarm_state(state)


def unregister_spawned_worker(session_name: str) -> None:
    """Remove `wts-<slug>` from the tracked set (called at teardown)."""
    state = load_swarm_state()
    tracked = set(state.get("spawned") or [])
    tracked.discard(session_name)
    state["spawned"] = sorted(tracked)
    save_swarm_state(state)


def tracked_spawned_workers() -> set[str]:
    """Return the current tracked set of workgraph-spawned worker names."""
    state = load_swarm_state()
    return set(state.get("spawned") or [])


_TICKET_RE = re.compile(r"\b([A-Z]+-\d+)\b")
_PR_IN_TEXT_RE = re.compile(r"\bPR[ -]?#?(\d+)\b", re.IGNORECASE)


def derive_slug_from_brief(brief: str) -> str:
    brief = (brief or "").strip()
    if not brief:
        return "untitled"
    m = _TICKET_RE.search(brief)
    if m:
        return m.group(1).lower()
    m = _PR_IN_TEXT_RE.search(brief)
    if m:
        return f"pr-{m.group(1)}"
    words = re.findall(r"[A-Za-z0-9]+", brief.lower())
    if not words:
        return "untitled"
    return "-".join(words[:5])[:48] or "untitled"


def render_demand_table(demands: list[dict]) -> list[str]:
    lines = [
        f"{pad('#', 3)} {pad('id', 18)} {pad('status', 10)} {pad('claimedBy', 22)} brief",
        f"{'-' * 3} {'-' * 18} {'-' * 10} {'-' * 22} {'-' * 40}",
    ]
    for idx, d in enumerate(demands, 1):
        lines.append(
            f"{pad(str(idx), 3)} {pad(d.get('id', '-'), 18)} {pad(d.get('status', '-'), 10)} {pad(d.get('claimedBy') or '-', 22)} {d.get('brief', '')}"
        )
    if len(lines) == 2:
        lines.append("(no demands)")
    return lines


def render_demand_tree(demands: list[dict]) -> list[str]:
    """Tree rendering: parents first, children indented under them."""
    by_id = {d["id"]: d for d in demands}
    children_by_parent: dict[str | None, list[dict]] = {}
    for d in demands:
        children_by_parent.setdefault(d.get("parentId"), []).append(d)
    for key in children_by_parent:
        children_by_parent[key].sort(key=lambda d: d.get("createdAt", ""))

    index = {d["id"]: d for d in demands}

    lines: list[str] = []
    lines.append(
        f"{pad('#', 3)} {pad('id', 18)} {pad('status', 10)} {pad('claimedBy', 22)} brief"
    )
    lines.append(
        f"{'-' * 3} {'-' * 18} {'-' * 10} {'-' * 22} {'-' * 40}"
    )

    counter = {"n": 0}

    def _emit(d: dict, depth: int) -> None:
        counter["n"] += 1
        idx = counter["n"]
        indent = "  " * depth
        brief = d.get("brief", "")
        suffix = ""
        deps = d.get("dependsOn") or []
        if deps:
            dep_states = []
            for dep_id in deps:
                dep = index.get(dep_id)
                dep_state = (dep or {}).get("status", "missing")
                dep_states.append(f"{dep_id}:{dep_state}")
            suffix = f"  [deps: {', '.join(dep_states)}]"
        lines.append(
            f"{pad(str(idx), 3)} {pad(d.get('id', '-'), 18)} {pad(d.get('status', '-'), 10)} {pad(d.get('claimedBy') or '-', 22)} {indent}{brief}{suffix}"
        )
        # rollup counters for parents
        children = children_by_parent.get(d["id"], [])
        if children:
            total = len(children)
            done = sum(1 for c in children if (c.get("status") or "open") == "resolved")
            claimed = sum(1 for c in children if (c.get("status") or "open") == "claimed")
            lines.append(
                f"{'':3} {'':18} {'':10} {'':22} {indent}  \u2514\u2500 children: {done}/{total} resolved, {claimed} claimed"
            )
        for child in children:
            _emit(child, depth + 1)

    # top-level first
    for d in children_by_parent.get(None, []):
        _emit(d, 0)
    # orphans (parentId points to unknown demand)
    for d in demands:
        if d.get("parentId") and d.get("parentId") not in by_id:
            _emit(d, 0)

    if counter["n"] == 0:
        lines.append("(no demands)")
    return lines


# ---------------------------------------------------------------------------
# Phase 5 (promoted): completion criteria evaluation
# ---------------------------------------------------------------------------


def evaluate_done(snapshot: SessionSnapshot) -> dict:
    """Derive readiness from intent + artifacts. Returns a small report.

    Heuristics (extensible):
      - If status is already 'done' or 'dead', report reflects that.
      - If any artifact of kind 'pr' exists, mark 'ready_for_review' True.
      - If intent.doneWhen is set:
          * if it mentions 'pr', require a 'pr' artifact
          * if it mentions 'test' or 'tests', look for a 'test' artifact whose
            summary has '0 failing' (case-insensitive) to mark tests-green
          * if it mentions 'merge' or 'merged', require resolution note
            including 'merged' OR an artifact kind 'pr' with payload.merged=True
    """
    artifacts = read_artifacts(snapshot.id)
    has_pr = any(a.get("kind") == "pr" for a in artifacts)
    merged_pr = any(
        a.get("kind") == "pr" and (a.get("payload") or {}).get("merged") is True
        for a in artifacts
    )
    tests_green = any(
        a.get("kind") == "test" and "0 failing" in (a.get("summary") or "").lower()
        for a in artifacts
    )

    done_when = (snapshot.intent.doneWhen or "").strip()
    needs_pr = "pr" in done_when.lower() if done_when else False
    needs_tests = any(tok in done_when.lower() for tok in ["test", "tests"]) if done_when else False
    needs_merge = any(tok in done_when.lower() for tok in ["merge", "merged"]) if done_when else False

    satisfied = True
    unmet: list[str] = []
    if done_when:
        if needs_pr and not has_pr:
            satisfied = False
            unmet.append("no PR artifact")
        if needs_tests and not tests_green:
            satisfied = False
            unmet.append("tests not marked '0 failing'")
        if needs_merge and not merged_pr:
            satisfied = False
            unmet.append("PR not marked merged")
    else:
        # Without done-when, do not claim satisfaction.
        satisfied = False
        unmet.append("no done-when declared")

    suggestion: str | None = None
    if snapshot.status not in ("done", "dead") and satisfied:
        suggestion = "done"
    elif snapshot.status not in ("done", "dead") and has_pr and not satisfied:
        suggestion = "needs-review"

    return {
        "doneWhen": done_when or None,
        "hasPR": has_pr,
        "mergedPR": merged_pr,
        "testsGreen": tests_green,
        "satisfied": satisfied,
        "unmet": unmet,
        "suggestion": suggestion,
    }


# ---------------------------------------------------------------------------
# Phase 2: artifact ledger
# ---------------------------------------------------------------------------


def _artifacts_path(session_id: str) -> Path:
    return ARTIFACTS_DIR / f"{_safe_session_id(session_id)}.jsonl"


def append_artifact(session_id: str, *, kind: str, payload: dict | None = None, summary: str | None = None, dedupe_key: str | None = None) -> dict | None:
    """Append an artifact entry for a session. Optionally dedupe by key."""
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    path = _artifacts_path(session_id)
    if dedupe_key:
        existing = read_artifacts(session_id)
        for entry in existing:
            if entry.get("dedupe_key") == dedupe_key:
                return None
    record: dict = {
        "at": _now_iso(),
        "kind": kind,
    }
    if summary:
        record["summary"] = summary
    if payload:
        record["payload"] = payload
    if dedupe_key:
        record["dedupe_key"] = dedupe_key
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
    return record


def read_artifacts(session_id: str, *, limit: int | None = None) -> list[dict]:
    path = _artifacts_path(session_id)
    if not path.exists():
        return []
    try:
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except Exception:
        return []
    parsed: list[dict] = []
    for ln in lines:
        try:
            parsed.append(json.loads(ln))
        except Exception:
            continue
    if limit:
        parsed = parsed[-limit:]
    return parsed


def count_artifacts(session_id: str) -> int:
    path = _artifacts_path(session_id)
    if not path.exists():
        return 0
    try:
        return sum(1 for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip())
    except Exception:
        return 0


def render_artifacts(session_id: str, artifacts: list[dict]) -> list[str]:
    lines = [f"Artifacts for {session_id}: {len(artifacts)}"]
    if not artifacts:
        lines.append("  (none)")
        return lines
    for a in artifacts:
        at = a.get("at", "")
        kind = a.get("kind", "artifact")
        summary = a.get("summary") or ""
        payload = a.get("payload") or {}
        hint = ""
        if kind == "pr" and payload.get("url"):
            hint = f" url={payload['url']}"
        elif kind == "files" and payload.get("paths"):
            paths = payload["paths"]
            sample = ", ".join(paths[:3])
            more = f" (+{len(paths) - 3} more)" if len(paths) > 3 else ""
            hint = f" paths={sample}{more}"
        elif kind == "file" and payload.get("path"):
            hint = f" path={payload['path']}"
        lines.append(f"  [{at}] {kind}: {summary}{hint}")
    return lines


def read_requests(session_id: str, *, limit: int | None = None) -> list[dict]:
    path = _requests_path(session_id)
    if not path.exists():
        return []
    try:
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except Exception:
        return []
    parsed: list[dict] = []
    for ln in lines:
        try:
            parsed.append(json.loads(ln))
        except Exception:
            continue
    if limit:
        parsed = parsed[-limit:]
    return parsed


def render_requests(session_id: str, requests: list[dict]) -> list[str]:
    lines = [f"Requests for {session_id}: {len(requests)}"]
    if not requests:
        lines.append("  (none)")
        return lines
    for r in requests:
        ts = r.get("createdAt", "")
        frm = r.get("from", "-")
        typ = r.get("type", "request")
        body = (r.get("body") or "").replace("\n", " ")
        lines.append(f"  [{ts}] {typ} from {frm}: {body}")
    return lines


def list_snapshots() -> list[SessionSnapshot]:
    if not SESSIONS_DIR.exists():
        return []
    snapshots: list[SessionSnapshot] = []
    for path in sorted(SESSIONS_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            data.setdefault("source", "wts" if str(data.get("tmuxSession", "")).startswith("wts-") else "hermes")
            intent = SessionIntent.from_dict(data.get("intent"))
            fields_by_name = SessionSnapshot.__dataclass_fields__
            scrubbed = {k: v for k, v in data.items() if k in fields_by_name and k not in ("intent",)}
            snapshots.append(SessionSnapshot(intent=intent, **scrubbed))
        except Exception:
            continue
    return snapshots


def find_snapshot(session_id: str) -> SessionSnapshot | None:
    session_id = session_id.strip()
    for snapshot in list_snapshots():
        if snapshot.id == session_id:
            return snapshot
    return None


def age(updated_at: str) -> str:
    try:
        delta = datetime.now() - datetime.fromisoformat(updated_at.replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return "?"
    mins = max(0, int(delta.total_seconds() // 60))
    if mins < 1:
        return "now"
    if mins < 60:
        return f"{mins}m"
    hours, rem = divmod(mins, 60)
    return f"{hours}h" if rem == 0 else f"{hours}h{rem}m"


def pad(value: str, width: int) -> str:
    if len(value) >= width:
        return value[: width - 1] + "…"
    return value + (" " * (width - len(value)))


def ordered_snapshots(snapshots: list[SessionSnapshot]) -> list[SessionSnapshot]:
    """Stable ordering used for numbering in the supervisor UI."""
    return sorted(snapshots, key=lambda s: s.id)


def render_snapshot_table(snapshots: list[SessionSnapshot]) -> list[str]:
    lines = [
        f"{pad('#', 3)} {pad('session', 22)} {pad('src', 4)} {pad('status', 12)} {pad('age', 8)} {pad('art', 4)} {pad('branch', 22)} task / progress",
        f"{'-' * 3} {'-' * 22} {'-' * 4} {'-' * 12} {'-' * 8} {'-' * 4} {'-' * 22} {'-' * 30}",
    ]
    for idx, snapshot in enumerate(ordered_snapshots(snapshots), 1):
        detail = snapshot.blockedReason or snapshot.intent.goal or snapshot.lastProgress or snapshot.task or ""
        art = count_artifacts(snapshot.id)
        art_str = str(art) if art else "-"
        lines.append(
            f"{pad(str(idx), 3)} {pad(snapshot.id, 22)} {pad(snapshot.source, 4)} {pad(snapshot.status, 12)} {pad(age(snapshot.updatedAt), 8)} {pad(art_str, 4)} {pad(snapshot.branch or '-', 22)} {detail}"
        )
        sub_lines: list[str] = []
        if snapshot.claim:
            sub_lines.append(f"claim: {snapshot.claim}")
        if snapshot.sessionFile:
            sub_lines.append(f"session: {Path(snapshot.sessionFile).name}")
        if snapshot.intent.touches:
            sub_lines.append("touches: " + ", ".join(snapshot.intent.touches[:4]) + (" …" if len(snapshot.intent.touches) > 4 else ""))
        if snapshot.intent.produces:
            sub_lines.append("produces: " + ", ".join(snapshot.intent.produces[:3]))
        for sub in sub_lines:
            lines.append(f"{'':3} {'':22} {'':4} {'':12} {'':8} {'':4} {'':22} {sub}")
    if len(lines) == 2:
        lines.append("(no workgraph sessions)")
    return lines


# ---------------------------------------------------------------------------
# Phase 2: attention derivation
# ---------------------------------------------------------------------------


STALE_WORKING_MINS = 10
STALE_WAITING_MINS = 30
STALE_REVIEW_MINS = 60
DEAD_MINS = 24 * 60


def _age_minutes(updated_at: str) -> float:
    try:
        dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return float("inf")
    return max(0.0, (datetime.now() - dt).total_seconds() / 60.0)


def _has_pr_url(text: str | None) -> bool:
    if not text:
        return False
    t = text.lower()
    return ("github.com/" in t and "/pull/" in t) or "pr opened" in t


def derive_attention(snapshots: list[SessionSnapshot]) -> dict:
    blocked: list[SessionSnapshot] = []
    stale: list[SessionSnapshot] = []
    ready_for_review: list[SessionSnapshot] = []
    done: list[SessionSnapshot] = []
    dead: list[SessionSnapshot] = []
    active: list[SessionSnapshot] = []

    for s in snapshots:
        mins = _age_minutes(s.updatedAt)
        if mins >= DEAD_MINS:
            dead.append(s)
            continue
        if s.status == "blocked":
            blocked.append(s)
            continue
        if s.status == "done":
            done.append(s)
            continue
        if s.status == "needs-review" or _has_pr_url(s.lastProgress) or _has_pr_url(s.task):
            ready_for_review.append(s)
            continue
        if s.status == "working" and mins >= STALE_WORKING_MINS:
            stale.append(s)
            continue
        if s.status == "waiting" and mins >= STALE_WAITING_MINS:
            stale.append(s)
            continue
        active.append(s)

    return {
        "blocked": blocked,
        "stale": stale,
        "ready_for_review": ready_for_review,
        "done": done,
        "dead": dead,
        "active": active,
    }


def _summary_line(counts: dict[str, int]) -> str:
    parts: list[str] = []
    order = [
        ("active", "active"),
        ("blocked", "blocked"),
        ("stale", "stale"),
        ("ready_for_review", "ready for review"),
        ("done", "done"),
        ("dead", "dead"),
    ]
    for key, label in order:
        n = counts.get(key, 0)
        if n:
            parts.append(f"{n} {label}")
    return " \u00b7 ".join(parts) if parts else "(no sessions)"


def _normalize_path_for_overlap(cwd: str, path: str) -> str:
    """Best-effort canonical form of a touches entry for overlap matching."""
    path = path.strip()
    if not path:
        return ""
    if path.startswith("/"):
        return path.rstrip("/")
    return str((Path(cwd or ".") / path).resolve())


def derive_conflicts(snapshots: list[SessionSnapshot]) -> dict:
    """Compute cross-session overlaps using intent fields.

    Only considers sessions that are still in play (not done/dead) to reduce noise.
    """
    live = [s for s in snapshots if s.status not in ("done", "dead")]
    # path conflicts from intent.touches
    path_to_ids: dict[str, list[str]] = {}
    for s in live:
        for raw in s.intent.touches or []:
            key = _normalize_path_for_overlap(s.cwd, raw)
            if not key:
                continue
            path_to_ids.setdefault(key, []).append(s.id)
    path_conflicts: list[dict] = []
    for key, ids in path_to_ids.items():
        unique_ids = sorted(set(ids))
        if len(unique_ids) >= 2:
            path_conflicts.append({"path": key, "sessions": unique_ids})

    # produces/needs matches (case-insensitive substring)
    def _tokens(values: list[str]) -> list[str]:
        return [v.strip().lower() for v in (values or []) if v and v.strip()]

    produces_index: dict[str, list[str]] = {}
    for s in live:
        for p in _tokens(s.intent.produces):
            produces_index.setdefault(p, []).append(s.id)

    dependency_matches: list[dict] = []
    for s in live:
        for need in _tokens(s.intent.needs):
            for producer_key, producer_ids in produces_index.items():
                if producer_key == need or need in producer_key or producer_key in need:
                    for pid in producer_ids:
                        if pid == s.id:
                            continue
                        dependency_matches.append(
                            {
                                "consumer": s.id,
                                "producer": pid,
                                "need": need,
                                "produces": producer_key,
                            }
                        )

    # goal overlap (very simple: same non-empty goal string, case-insensitive)
    goal_to_ids: dict[str, list[str]] = {}
    for s in live:
        if s.intent.goal:
            goal_to_ids.setdefault(s.intent.goal.strip().lower(), []).append(s.id)
    goal_overlaps: list[dict] = []
    for goal, ids in goal_to_ids.items():
        unique_ids = sorted(set(ids))
        if len(unique_ids) >= 2:
            goal_overlaps.append({"goal": goal, "sessions": unique_ids})

    return {
        "path_conflicts": path_conflicts,
        "dependency_matches": dependency_matches,
        "goal_overlaps": goal_overlaps,
    }


def render_attention(snapshots: list[SessionSnapshot]) -> list[str]:
    attention = derive_attention(snapshots)
    counts = {k: len(v) for k, v in attention.items()}
    numbering = {s.id: i for i, s in enumerate(ordered_snapshots(snapshots), 1)}
    conflicts = derive_conflicts(snapshots)
    lines: list[str] = []
    lines.append(f"Summary: {_summary_line(counts)}")
    total_conflicts = len(conflicts["path_conflicts"]) + len(conflicts["dependency_matches"]) + len(conflicts["goal_overlaps"])
    if total_conflicts:
        lines.append(f"Overlaps: {len(conflicts['path_conflicts'])} path | {len(conflicts['dependency_matches'])} dep | {len(conflicts['goal_overlaps'])} goal")
    lines.append("")

    def add_bucket(title: str, bucket: list[SessionSnapshot]) -> None:
        if not bucket:
            return
        lines.append(f"{title} ({len(bucket)}):")
        for s in sorted(bucket, key=lambda s: s.id):
            detail = s.blockedReason or s.intent.goal or s.lastProgress or s.task or ""
            num = numbering.get(s.id, 0)
            lines.append(f"  {pad(f'#{num}', 4)} {pad(s.id, 22)} {pad(s.source, 4)} {pad(s.status, 12)} {pad(age(s.updatedAt), 8)} {detail}")
        lines.append("")

    add_bucket("Blocked", attention["blocked"])
    add_bucket("Stale", attention["stale"])
    add_bucket("Ready for review", attention["ready_for_review"])
    add_bucket("Active", attention["active"])
    add_bucket("Done", attention["done"])
    add_bucket("Dead", attention["dead"])

    def _fmt_ids(ids: list[str]) -> str:
        return ", ".join(f"#{numbering.get(i, '?')} {i}" for i in ids)

    if conflicts["path_conflicts"] or conflicts["dependency_matches"] or conflicts["goal_overlaps"]:
        lines.append("Conflicts:")
        for c in conflicts["path_conflicts"]:
            lines.append(f"  path    {c['path']}  ←  {_fmt_ids(c['sessions'])}")
        for c in conflicts["dependency_matches"]:
            producer = c["producer"]
            consumer = c["consumer"]
            lines.append(
                f"  dep     {_fmt_ids([producer])} produces '{c['produces']}' → {_fmt_ids([consumer])} needs '{c['need']}'"
            )
        for c in conflicts["goal_overlaps"]:
            lines.append(f"  goal    '{c['goal']}'  ←  {_fmt_ids(c['sessions'])}")
        lines.append("")

    if not any(attention.values()) and not total_conflicts:
        lines.append("(no workgraph sessions)")
    return lines


def _first_text_block(content) -> str | None:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            return block["text"]
    return None


def read_session_context_preview(session_file: str | None, limit: int = 3) -> SessionContextPreview | None:
    if not session_file:
        return None
    path = Path(session_file)
    if not path.exists():
        return None

    user: list[str] = []
    assistant: list[str] = []
    tool_results: list[str] = []

    lines = path.read_text(encoding="utf-8").splitlines()
    for raw in reversed(lines):
        if not raw.strip():
            continue
        try:
            entry = json.loads(raw)
        except Exception:
            continue
        if entry.get("type") != "message" or not isinstance(entry.get("message"), dict):
            continue
        msg = entry["message"]
        role = msg.get("role")
        if role == "user" and len(user) < limit:
            text = _first_text_block(msg.get("content"))
            if text:
                user.insert(0, text)
        elif role == "assistant" and len(assistant) < limit:
            text = _first_text_block(msg.get("content"))
            if text:
                assistant.insert(0, text)
        elif role == "toolResult" and len(tool_results) < limit:
            text = _first_text_block(msg.get("content"))
            if text:
                tool_results.insert(0, f"[{msg.get('toolName', 'tool')}] {text}")
        if len(user) >= limit and len(assistant) >= limit and len(tool_results) >= limit:
            break

    return SessionContextPreview(
        sessionFile=str(path),
        user=user,
        assistant=assistant,
        toolResults=tool_results,
    )


def read_hermes_session_context_preview(session_id: str | None, limit: int = 3) -> SessionContextPreview | None:
    if not session_id:
        return None
    try:
        from hermes_state import SessionDB

        db = SessionDB()
        try:
            messages = db.get_messages_as_conversation(session_id)
        finally:
            db.close()
    except Exception:
        return None

    user: list[str] = []
    assistant: list[str] = []
    tool_results: list[str] = []
    for msg in reversed(messages):
        role = msg.get('role')
        if role == 'user' and len(user) < limit:
            text = _first_text_block(msg.get('content'))
            if text:
                user.insert(0, text)
        elif role == 'assistant' and len(assistant) < limit:
            text = _first_text_block(msg.get('content'))
            if text:
                assistant.insert(0, text)
        elif role == 'tool' and len(tool_results) < limit:
            text = _first_text_block(msg.get('content')) or str(msg.get('content') or '')
            tool_results.insert(0, f"[{msg.get('tool_name', 'tool')}] {text}")
        if len(user) >= limit and len(assistant) >= limit and len(tool_results) >= limit:
            break

    return SessionContextPreview(
        sessionFile=f"hermes:{session_id}",
        user=user,
        assistant=assistant,
        toolResults=tool_results,
    )


def render_context(snapshot: SessionSnapshot) -> list[str]:
    lines = [
        f"session: {snapshot.id}",
        f"status: {snapshot.status}",
        f"cwd: {snapshot.cwd}",
        f"branch: {snapshot.branch or '-'}",
        f"task: {snapshot.task or '-'}",
        f"claim: {snapshot.claim or '-'}",
        f"sessionFile: {snapshot.sessionFile or '-'}",
        f"hermesSessionId: {snapshot.hermesSessionId or '-'}",
    ]
    if not snapshot.intent.is_empty():
        lines.append("")
        lines.append("intent:")
        if snapshot.intent.goal:
            lines.append(f"  goal: {snapshot.intent.goal}")
        if snapshot.intent.plan:
            lines.append("  plan:")
            for step in snapshot.intent.plan:
                lines.append(f"    - {step}")
        if snapshot.intent.produces:
            lines.append("  produces: " + ", ".join(snapshot.intent.produces))
        if snapshot.intent.touches:
            lines.append("  touches: " + ", ".join(snapshot.intent.touches))
        if snapshot.intent.needs:
            lines.append("  needs: " + ", ".join(snapshot.intent.needs))
        if snapshot.intent.doneWhen:
            lines.append(f"  done-when: {snapshot.intent.doneWhen}")
    # Prefer Hermes session DB when present (that's where Hermes workers publish).
    # Fall back to pi session JSONL for pi-based workers.
    preview = (
        read_hermes_session_context_preview(snapshot.hermesSessionId)
        or read_session_context_preview(snapshot.sessionFile)
    )
    if not preview:
        lines += ["", "No readable pi session context found."]
        return lines

    def add_section(title: str, values: list[str]) -> None:
        lines.append("")
        lines.append(f"{title}:")
        if not values:
            lines.append("  (none)")
            return
        for value in values:
            lines.append(f"  - {' '.join(value.split())[:220]}")

    add_section("Recent user", preview.user)
    add_section("Recent assistant", preview.assistant)
    add_section("Recent tool results", preview.toolResults)
    return lines
