"""Spawn a new wts worker bound to an open demand.

Contract (MVP):
  - No args: pick oldest open demand (FIFO).
  - With id:  spawn for that specific demand (must still be 'open').
  - Derives slug from brief (ticket regex / PR# / slugified words).
  - Runs `wts new <slug> '<brief>'` as a subprocess.
  - Polls for the resulting tmux session name on the vm socket first, then default.
  - Seeds `.hermes-request.txt` in the worker's cwd so its agent auto-claims
    the demand on first turn.
  - Optimistically stamps the demand as claimed by `pending-<slug>` so no
    second spawner double-grabs it.
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass

import os
from pathlib import Path

from hermes_cli.workgraph import (
    DEFAULT_REPO,
    claim_demand,
    current_snapshot_id,
    derive_slug_from_brief,
    oldest_open_demand,
    read_demand,
    resolve_repo,
    write_worker_request_file,
)


def _resolve_repo_dir(repo: str) -> Path:
    """Resolve `<repo>` to the absolute project dir wts will worktree from.

    Honors $WTS_CODE_DIR / $AGENT_CODE_DIR (same env vars wts itself uses);
    falls back to ~/code.
    """
    base = os.environ.get("WTS_CODE_DIR") or os.environ.get("AGENT_CODE_DIR") or str(Path.home() / "code")
    return Path(base) / repo


@dataclass
class SpawnPlan:
    demand_id: str
    brief: str
    slug: str
    wts_cmd: list[str]
    # Directory to run `wts new` from. Critical: wts creates the worktree
    # adjacent to its own cwd (`<cwd>-<slug>`), so if we run it from the
    # wrong directory the worker ends up editing the wrong repo.
    wts_cwd: str
    repo: str


@dataclass
class SpawnResult:
    demand_id: str
    brief: str
    slug: str
    tmux_session: str | None
    cwd: str | None
    request_file: str | None
    pending_claim: str
    ok: bool
    error: str | None = None


def plan_spawn(
    demand_id: str | None, slug_override: str | None = None
) -> tuple[SpawnPlan | None, str | None]:
    """Return (plan, error). Exactly one is non-None."""
    if demand_id:
        record = read_demand(demand_id)
        if not record:
            return None, f"no demand found: {demand_id}"
        if (record.get("status") or "open") != "open":
            return (
                None,
                f"demand {demand_id} is {record.get('status')} (claimedBy={record.get('claimedBy')})",
            )
    else:
        record = oldest_open_demand()
        if not record:
            return None, "no open demands to spawn"

    brief = record.get("brief") or "(no brief)"
    slug = slug_override or derive_slug_from_brief(brief)

    # Resolve the target repo — demands created before the `repo` field
    # existed fall back to DEFAULT_REPO. wts spawns worktrees adjacent to
    # its own cwd, so we set wts_cwd to the repo's project root.
    repo = resolve_repo(record)
    project_dir = _resolve_repo_dir(repo)
    if not project_dir.is_dir():
        return (
            None,
            f"demand {record['id']} targets repo '{repo}' but {project_dir} does not exist. "
            f"Either create the repo checkout there, set HERMES_DEFAULT_REPO, "
            f"or update the demand's repo field."
        )

    # `wts new` takes no session-name argument — all positional args are
    # concatenated into the prompt. Pass only the brief; wts will generate
    # its own branch/session name (e.g. "wts-isle-palm-gleam"). We detect
    # the resulting session by diffing tmux sessions pre/post-spawn, not by
    # slug match.
    return (
        SpawnPlan(
            demand_id=record["id"],
            brief=brief,
            slug=slug,
            wts_cmd=["wts", "new", brief],
            wts_cwd=str(project_dir),
            repo=repo,
        ),
        None,
    )


def _build_worker_request_body(demand_id: str, brief: str) -> str:
    """Text dropped into the worker's `.hermes-request.txt`.

    The hermes-request pi extension injects this text into the worker's
    first prompt. Workers run `pi`, not the hermes REPL, so they cannot use
    `/wg-claim` / `/wg-resolve` slash commands — they must shell out to the
    `hermes wg-claim` / `hermes wg-resolve` CLI subcommands via their bash
    tool. This body tells them exactly how.
    """
    return (
        f"You are a workgraph worker for demand {demand_id}.\n"
        f"\n"
        f"Environment notes:\n"
        f"  - The `hermes` CLI is already on your PATH. Do NOT try to\n"
        f"    `source venv/bin/activate` — the worktree has no venv.\n"
        f"  - Run commands from the current cwd (your worktree).\n"
        f"\n"
        f"Step 1 — claim the demand (required, first thing):\n"
        f"    bash: hermes wg-claim {demand_id}\n"
        f"\n"
        f"Step 2 — do the work described in the brief below.\n"
        f"\n"
        f"    If the brief turns out to be too big to finish in one session, you\n"
        f"    can split it into sub-demands that other workers will pick up:\n"
        f"      bash: hermes wg-split {demand_id} '<sub-brief>'\n"
        f"          — creates a child of this demand (inherits this repo). Add\n"
        f"            --depends-on D-a,D-b to block the child on other demands.\n"
        f"      bash: hermes wg-create '<unrelated follow-up>' [--repo <name>]\n"
        f"          — creates a standalone demand (defaults to this repo).\n"
        f"    Only split when scope genuinely exceeds one session. If you do\n"
        f"    split, you can still finish your own part and resolve normally;\n"
        f"    the children are tracked independently.\n"
        f"\n"
        f"Step 3 — if you made ANY changes to files in the worktree, push them first:\n"
        f"    bash: git add -A && git commit -m '<summary>' && git push -u origin HEAD\n"
        f"\n"
        f"    If this demand should become a PR, open it now:\n"
        f"    bash: gh pr create --fill\n"
        f"\n"
        f"    Skip Step 3 entirely if the worktree has no file changes\n"
        f"    (e.g. the work only wrote to /tmp or a shared database).\n"
        f"\n"
        f"Step 3b — if you opened a PR, check CI before resolving:\n"
        f"    bash: gh pr checks --watch --fail-fast\n"
        f"\n"
        f"    If CI fails, diagnose the failure, fix the code, push again,\n"
        f"    and re-check. Repeat until CI is green. Do NOT wait for human\n"
        f"    feedback — you are autonomous. Do NOT resolve with failing CI.\n"
        f"\n"
        f"Step 4 — resolve the demand with a short summary:\n"
        f"    bash: hermes wg-resolve {demand_id} <one-line summary of what shipped>\n"
        f"\n"
        f"Step 5 — free your swarm slot so another worker can start:\n"
        f"    bash: hermes wg-teardown\n"
        f"\n"
        f"    This schedules a detached `wts rm` that removes your tmux\n"
        f"    session, your git worktree, and your branch. It REFUSES to\n"
        f"    run if the worktree is dirty or has unpushed commits — so\n"
        f"    complete Step 3 first if you touched any files. Your session\n"
        f"    will die shortly after this call returns — that is expected.\n"
        f"    Your pi conversation log at ~/.pi/agent/sessions/... survives.\n"
        f"\n"
        f"IMPORTANT: Never wait for human feedback. You are fully autonomous.\n"
        f"Work through every step above without stopping. If you truly cannot\n"
        f"proceed (e.g. missing permissions, ambiguous requirements that\n"
        f"cannot be resolved by reading the codebase), leave the demand\n"
        f"claimed and stop; the supervisor will follow up.\n"
        f"\n"
        f"--- Demand brief ---\n"
        f"{brief}\n"
    )


def _list_tmux_sessions(socket: str | None, timeout: float = 2.0) -> list[str]:
    cmd = ["tmux"]
    if socket:
        cmd += ["-L", socket]
    cmd += ["list-sessions", "-F", "#S"]
    try:
        out = subprocess.check_output(
            cmd, stderr=subprocess.DEVNULL, text=True, timeout=timeout
        )
    except Exception:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _pane_cwd(session: str, socket: str | None) -> str | None:
    cmd = ["tmux"]
    if socket:
        cmd += ["-L", socket]
    cmd += ["display-message", "-p", "-t", session, "#{pane_current_path}"]
    try:
        return subprocess.check_output(
            cmd, stderr=subprocess.DEVNULL, text=True, timeout=2
        ).strip() or None
    except Exception:
        return None


def find_new_tmux_session(
    slug: str, before: set[str], *, timeout_s: float = 15.0
) -> tuple[str | None, str | None, str | None]:
    """Poll tmux sockets for a new `wts-*` session that wasn't there before.

    `slug` is advisory: if a new session happens to contain the slug we prefer
    it; otherwise we take any new `wts-*` session. `wts new` auto-generates
    session names (e.g. "wts-isle-palm-gleam"), so the slug rarely matches.

    Returns (session_name, socket, cwd). (None, None, None) on timeout.
    """
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        for socket in ("vm", None):
            current = _list_tmux_sessions(socket)
            new = [
                s for s in current
                if s not in before and s.startswith("wts-")
            ]
            if new:
                # Prefer exact slug match if we got lucky, then any slug hit,
                # else the alphabetically-first new wts-* session (stable).
                preferred = next(
                    (s for s in new if s == f"wts-{slug}"),
                    next((s for s in new if slug and slug in s),
                         sorted(new)[0]),
                )
                cwd = _pane_cwd(preferred, socket)
                return preferred, socket, cwd
        time.sleep(0.25)
    return None, None, None


def run_spawn(
    demand_id: str | None = None,
    *,
    slug_override: str | None = None,
    dry_run: bool = False,
) -> SpawnResult | str:
    """Execute the spawn. Returns SpawnResult on success, error string on failure."""
    plan, err = plan_spawn(demand_id, slug_override=slug_override)
    if err:
        return err
    assert plan is not None

    pending_claim = f"pending-{plan.slug}"

    if dry_run:
        return SpawnResult(
            demand_id=plan.demand_id,
            brief=plan.brief,
            slug=plan.slug,
            tmux_session=None,
            cwd=None,
            request_file=None,
            pending_claim=pending_claim,
            ok=True,
        )

    before: set[str] = set(_list_tmux_sessions("vm")) | set(
        _list_tmux_sessions(None)
    )

    try:
        claim_demand(plan.demand_id, claimed_by=pending_claim)
    except Exception as exc:
        return f"could not optimistically claim {plan.demand_id}: {exc}"

    try:
        completed = subprocess.run(
            plan.wts_cmd,
            cwd=plan.wts_cwd,  # repo-routing: wts creates worktrees adjacent to its cwd
            text=True,
            capture_output=True,
            timeout=60,
        )
    except Exception as exc:
        return f"wts invocation failed: {exc}"

    if completed.returncode != 0:
        return (
            f"wts exited with code {completed.returncode}: "
            f"{(completed.stderr or completed.stdout or '').strip()}"
        )

    session_name, _socket, cwd = find_new_tmux_session(plan.slug, before)
    # Register this worker in the swarm's tracked set so the fleet-count
    # filter counts it toward the cap. Human `wts new` sessions don't.
    if session_name:
        try:
            from hermes_cli.workgraph import register_spawned_worker
            register_spawned_worker(session_name)
        except Exception:
            # Non-fatal: the worker is still usable; it just won't count
            # toward the swarm cap until its tmux session is observed.
            pass
    request_file: str | None = None
    if cwd:
        try:
            path = write_worker_request_file(
                cwd,
                _build_worker_request_body(plan.demand_id, plan.brief),
                from_id=current_snapshot_id() or "hermes-spawner",
            )
            request_file = str(path)
        except Exception as exc:
            return (
                f"worker session {session_name} started but could not seed "
                f".hermes-request.txt: {exc}"
            )

    return SpawnResult(
        demand_id=plan.demand_id,
        brief=plan.brief,
        slug=plan.slug,
        tmux_session=session_name,
        cwd=cwd,
        request_file=request_file,
        pending_claim=pending_claim,
        ok=True,
    )
