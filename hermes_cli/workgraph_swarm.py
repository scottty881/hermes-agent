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

from hermes_cli.workgraph import (
    load_swarm_state,
    oldest_open_demand,
    save_swarm_state,
    tracked_spawned_workers,
    unregister_spawned_worker,
)
from hermes_cli.workgraph_spawner import run_spawn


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
