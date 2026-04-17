"""Lightweight swarm controller for workgraph.

- Persistent toggle + cap in ~/.pi/agent/workgraph/swarm.json
- `tick()` performs a single pass: respecting cap, spawn one runnable demand.
- `run(interval, cap)` loops ticks until toggled off or stopped.
- Fleet size is measured as the count of live `wts-*` tmux sessions across
  the `vm` and default sockets (deduped by name).
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass

import json
import pathlib

from hermes_cli.workgraph import (
    load_swarm_state,
    nudge_tmux_pane,
    oldest_open_demand,
    save_swarm_state,
    tracked_spawned_workers,
    unregister_spawned_worker,
)
from hermes_cli.workgraph_spawner import run_spawn

# Workers in "waiting" status longer than this get an auto-nudge.
STALE_WAIT_SECONDS = 120  # 2 minutes


def _live_wts_sessions() -> set[str]:
    """Return names of every currently-live `wts-*` tmux session."""
    names: set[str] = set()
    for sock in ("vm", None):
        cmd = ["tmux"]
        if sock:
            cmd += ["-L", sock]
        cmd += ["list-sessions", "-F", "#S"]
        try:
            out = subprocess.check_output(
                cmd, stderr=subprocess.DEVNULL, text=True, timeout=2
            )
        except Exception:
            continue
        for line in out.splitlines():
            name = line.strip()
            if name.startswith("wts-"):
                names.add(name)
    return names


def count_live_wts_sessions() -> int:
    """Number of workgraph-spawned workers currently live in tmux.

    Intersects the set of `wts-*` tmux sessions with the tracked set of
    workers the swarm itself spawned (see swarm.json `spawned`). Human
    workers created by `wts new` outside the swarm do NOT count.

    Side-effect: also prunes tracked entries for workers whose tmux
    session has disappeared (ungraceful exit, missed teardown, etc.).
    """
    live = _live_wts_sessions()
    tracked = tracked_spawned_workers()
    ours_live = tracked & live
    ours_dead = tracked - live
    # Lazy reap: if a tracked worker is no longer in tmux, drop it so we
    # don't stay falsely saturated after a crash.
    for dead in ours_dead:
        unregister_spawned_worker(dead)
    return len(ours_live)


@dataclass
class TickResult:
    spawned: bool
    demand_id: str | None
    reason: str


def tick(cap: int | None = None) -> TickResult:
    state = load_swarm_state()
    if cap is None:
        cap = int(state.get("cap") or 6)
    live = count_live_wts_sessions()
    if live >= cap:
        return TickResult(False, None, f"fleet at cap: {live}/{cap}")
    demand = oldest_open_demand()
    if not demand:
        return TickResult(False, None, "no runnable demands")
    result = run_spawn(demand_id=None)
    if isinstance(result, str):
        return TickResult(False, demand["id"], f"spawn error: {result}")
    return TickResult(True, result.demand_id, f"spawned {result.demand_id} ({result.slug})")


def nudge_stale_workers() -> list[str]:
    """Auto-poke workers that have been 'waiting' too long.

    Checks snapshot `updatedAt` + `status == 'waiting'` for tracked workers.
    If a worker has been waiting longer than STALE_WAIT_SECONDS, sends a
    tmux nudge telling it to continue autonomously.

    Returns list of session names that were nudged.
    """
    from datetime import datetime, timezone
    tracked = tracked_spawned_workers()
    if not tracked:
        return []
    snap_dir = pathlib.Path.home() / ".pi/agent/workgraph/sessions"
    if not snap_dir.exists():
        return []
    now = datetime.now(timezone.utc)
    nudged: list[str] = []
    for name in tracked:
        snap_path = snap_dir / f"{name}.json"
        if not snap_path.exists():
            continue
        try:
            snap = json.loads(snap_path.read_text())
        except Exception:
            continue
        if snap.get("status") != "waiting":
            continue
        updated = snap.get("updatedAt")
        if not updated:
            continue
        try:
            # Parse ISO timestamp (may have or lack Z/timezone)
            updated_str = updated.replace("Z", "+00:00")
            ts = datetime.fromisoformat(updated_str)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            age_s = (now - ts).total_seconds()
        except Exception:
            continue
        if age_s >= STALE_WAIT_SECONDS:
            msg = (
                "You have been idle. Continue working autonomously. "
                "Do not wait for human feedback. Complete the task, "
                "then run hermes wg-resolve and hermes wg-teardown."
            )
            if nudge_tmux_pane(name, msg):
                nudged.append(name)
    return nudged


def run_until_stopped(
    interval_s: float = 10.0,
    cap: int | None = None,
    max_ticks: int | None = None,
    on_tick=None,
) -> list[TickResult]:
    """Loop ticks until toggled off, max reached, or KeyboardInterrupt.

    If ``on_tick`` is provided, it is called with each TickResult as soon as
    the tick completes, so callers can stream progress instead of waiting for
    the loop to exit.
    """
    results: list[TickResult] = []
    ticks = 0
    while True:
        state = load_swarm_state()
        if not state.get("enabled"):
            final = TickResult(False, None, "swarm toggled off")
            results.append(final)
            if on_tick is not None:
                try:
                    on_tick(final)
                except Exception:
                    pass
            break
        effective_cap = cap if cap is not None else int(state.get("cap") or 6)
        result = tick(cap=effective_cap)
        results.append(result)
        # Nudge any tracked workers that have been idle too long.
        try:
            poked = nudge_stale_workers()
            if poked and on_tick:
                for name in poked:
                    on_tick(TickResult(False, None, f"nudged idle worker {name}"))
        except Exception:
            pass
        if on_tick is not None:
            try:
                on_tick(result)
            except Exception:
                pass
        ticks += 1
        if max_ticks is not None and ticks >= max_ticks:
            break
        time.sleep(interval_s)
    return results


def set_enabled(enabled: bool, *, cap: int | None = None) -> dict:
    state = load_swarm_state()
    state["enabled"] = bool(enabled)
    if cap is not None:
        state["cap"] = int(cap)
    save_swarm_state(state)
    return state
