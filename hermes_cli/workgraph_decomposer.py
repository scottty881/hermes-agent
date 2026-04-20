"""LLM-driven decomposer for workgraph demands.

Given a parent demand (existing or created inline from a brief), call an
auxiliary model to break the project into a list of ticketable tasks with
dependencies, then create them as child demands in topological order.

Safe properties:
  - All-or-nothing validation before creation: size cap, cycle detection,
    dangling dependency detection.
  - Topological creation so every child's `depends_on` is resolvable by id
    at creation time.
  - Dry-run support returns the plan without writing anything.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field

from hermes_cli.workgraph import (
    create_demand,
    list_demands,
    read_demand,
    split_demand,
)

logger = logging.getLogger(__name__)

MAX_TICKETS = 30
MIN_TICKETS = 1


@dataclass
class PlannedTicket:
    slug: str
    brief: str
    depends_on: list[str] = field(default_factory=list)
    rationale: str | None = None


@dataclass
class CreatedTicket:
    slug: str
    demand_id: str
    brief: str
    depends_on_ids: list[str] = field(default_factory=list)


@dataclass
class DecomposePlan:
    parent_id: str
    parent_brief: str
    tickets: list[PlannedTicket]
    topo_order: list[str]  # slugs in a valid creation order
    error: str | None = None


@dataclass
class DecomposeResult:
    plan: DecomposePlan
    created: list[CreatedTicket]
    error: str | None = None


SYSTEM_PROMPT = """You decompose a project brief into small ticketable tasks with dependencies.
Return ONLY a JSON array. No prose, no commentary, no markdown fences.
Each item has these fields:
  - slug: short kebab-case identifier, unique within this list
  - brief: one-line description of the ticket
  - depends_on: array of prior slugs (may be empty). Use only when work genuinely cannot start earlier.
  - rationale: short reason this ticket exists
Rules:
  - 1 to 15 items.
  - Keep each ticket small enough for one worker session.
  - Prefer parallelism: only add depends_on for real blockers.
  - No self-references and no cycles.
  - JSON only.
"""


USER_PROMPT_TEMPLATE = """Project brief:
{brief}

Extra notes:
{notes}
"""


def _invoke_llm(brief: str, notes: str | None, *, provider: str | None = None, model: str | None = None) -> list[dict]:
    """Call the auxiliary model and return parsed ticket dicts. Raises on failure."""
    from agent.auxiliary_client import call_llm, extract_content_or_reasoning

    user = USER_PROMPT_TEMPLATE.format(brief=brief.strip(), notes=(notes or "(none)").strip())
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]
    response = call_llm(
        task="compression",  # reuse an aux task slot; explicit model overrides below
        provider=provider,
        model=model,
        messages=messages,
        temperature=0.2,
        max_tokens=2000,
        timeout=90,
    )
    raw = extract_content_or_reasoning(response) or ""
    return _parse_tickets(raw)


_JSON_ARRAY_RE = re.compile(r"\[.*\]", re.DOTALL)


def _parse_tickets(raw: str) -> list[dict]:
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("model returned empty content")

    # Strip code fences if present
    if raw.startswith("```"):
        raw = raw.strip("`")
        # crude: drop leading language tag if any
        if raw.lower().startswith("json"):
            raw = raw[4:]
        raw = raw.strip()

    try:
        data = json.loads(raw)
    except Exception:
        # Fallback: try to extract an array substring
        m = _JSON_ARRAY_RE.search(raw)
        if not m:
            raise ValueError(f"model returned non-JSON: {raw[:200]!r}")
        data = json.loads(m.group(0))

    if not isinstance(data, list):
        raise ValueError("model JSON is not an array")
    return data


def _validate(tickets: list[dict]) -> list[PlannedTicket]:
    if not isinstance(tickets, list) or not tickets:
        raise ValueError("no tickets returned")
    if len(tickets) > MAX_TICKETS:
        raise ValueError(f"too many tickets: {len(tickets)} > {MAX_TICKETS}")
    if len(tickets) < MIN_TICKETS:
        raise ValueError(f"too few tickets: {len(tickets)} < {MIN_TICKETS}")

    out: list[PlannedTicket] = []
    slugs: set[str] = set()
    for idx, t in enumerate(tickets):
        if not isinstance(t, dict):
            raise ValueError(f"ticket {idx} is not an object")
        slug = (t.get("slug") or "").strip()
        brief = (t.get("brief") or "").strip()
        deps_raw = t.get("depends_on") or []
        rationale = (t.get("rationale") or "").strip() or None
        if not slug or not re.match(r"^[a-z0-9][a-z0-9-]*$", slug):
            raise ValueError(f"ticket {idx} has invalid slug: {slug!r}")
        if slug in slugs:
            raise ValueError(f"duplicate slug: {slug}")
        slugs.add(slug)
        if not brief:
            raise ValueError(f"ticket {slug} has empty brief")
        if not isinstance(deps_raw, list):
            raise ValueError(f"ticket {slug} depends_on is not a list")
        deps = [d for d in deps_raw if isinstance(d, str) and d.strip()]
        if slug in deps:
            raise ValueError(f"ticket {slug} depends on itself")
        out.append(PlannedTicket(slug=slug, brief=brief, depends_on=deps, rationale=rationale))

    # verify deps reference known slugs
    known = {t.slug for t in out}
    for t in out:
        for d in t.depends_on:
            if d not in known:
                raise ValueError(f"ticket {t.slug} depends on unknown slug: {d}")
    return out


def _topological_order(tickets: list[PlannedTicket]) -> list[str]:
    """Kahn's algorithm. Raises on cycle."""
    indeg: dict[str, int] = {t.slug: len(t.depends_on) for t in tickets}
    children: dict[str, list[str]] = {t.slug: [] for t in tickets}
    for t in tickets:
        for dep in t.depends_on:
            children[dep].append(t.slug)

    queue = [slug for slug, n in indeg.items() if n == 0]
    order: list[str] = []
    while queue:
        queue.sort()  # deterministic
        node = queue.pop(0)
        order.append(node)
        for child in children[node]:
            indeg[child] -= 1
            if indeg[child] == 0:
                queue.append(child)

    if len(order) != len(tickets):
        remaining = [s for s, n in indeg.items() if n > 0]
        raise ValueError(f"cycle detected among: {', '.join(remaining)}")
    return order


def plan_decompose(
    *,
    parent_id: str | None,
    from_brief: str | None,
    notes: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    from_linear: str | None = None,
    linear_state_types: tuple[str, ...] | None = None,
    repo: str | None = None,
) -> tuple[DecomposePlan | None, str | None]:
    """Build the decomposition plan. Returns (plan, error); exactly one non-None.

    Sources (mutually exclusive):
      - parent_id: existing demand whose brief is handed to an LLM
      - from_brief: new brief, parent demand created inline, LLM decomposes
      - from_linear: Linear project URL/id; issues become tickets (no LLM)
    """
    picked = [p for p in (parent_id, from_brief, from_linear) if p]
    if len(picked) == 0:
        return None, "pass a parent id, --from-brief, or --from-linear"
    if len(picked) > 1:
        return None, "pass only one of parent id, --from-brief, or --from-linear"

    # Linear path: pure import, skip LLM.
    if from_linear:
        try:
            from hermes_cli.workgraph_linear import (
                fetch_project,
                snapshot_to_planned_tickets,
            )
        except Exception as exc:
            return None, f"linear support unavailable: {exc}"
        try:
            snapshot = fetch_project(from_linear)
        except Exception as exc:
            return None, f"linear fetch failed: {exc}"

        state_types = linear_state_types or ("backlog", "unstarted", "started")
        planned_raw = snapshot_to_planned_tickets(
            snapshot, state_types=state_types
        )
        if not planned_raw:
            return None, (
                f"linear project '{snapshot.name}' has no open issues in states "
                f"{', '.join(state_types)}"
            )

        parent_brief = f"{snapshot.name}" if not notes else f"{snapshot.name} — {notes}"
        parent_notes = (
            f"{snapshot.description or ''}\n\nLinear project: {snapshot.url}".strip()
        )
        created = create_demand(
            brief=parent_brief,
            notes=parent_notes or None,
            tags=[f"linear-project:{snapshot.id}"],
            repo=repo,
        )
        resolved_parent_id = created["id"]

        try:
            tickets = _validate(planned_raw)
            order = _topological_order(tickets)
        except Exception as exc:
            return None, f"linear issues invalid as tickets: {exc}"

        return (
            DecomposePlan(
                parent_id=resolved_parent_id,
                parent_brief=parent_brief,
                tickets=tickets,
                topo_order=order,
            ),
            None,
        )

    # Existing paths: parent_id or from_brief feed an LLM.
    parent_brief: str
    resolved_parent_id: str
    if parent_id:
        record = read_demand(parent_id)
        if not record:
            return None, f"no demand found: {parent_id}"
        parent_brief = record.get("brief") or ""
        resolved_parent_id = record["id"]
    else:
        parent_brief = (from_brief or "").strip()
        if not parent_brief:
            return None, "--from-brief is empty"
        created = create_demand(brief=parent_brief)
        resolved_parent_id = created["id"]

    try:
        raw = _invoke_llm(parent_brief, notes, provider=provider, model=model)
    except Exception as exc:
        return None, f"LLM call failed: {exc}"

    try:
        tickets = _validate(raw)
        order = _topological_order(tickets)
    except Exception as exc:
        return None, f"model output invalid: {exc}"

    return (
        DecomposePlan(
            parent_id=resolved_parent_id,
            parent_brief=parent_brief,
            tickets=tickets,
            topo_order=order,
        ),
        None,
    )


def _existing_children(parent_id: str) -> list[dict]:
    return [d for d in list_demands() if d.get("parentId") == parent_id]


def run_decompose(
    *,
    parent_id: str | None,
    from_brief: str | None,
    notes: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    from_linear: str | None = None,
    linear_state_types: tuple[str, ...] | None = None,
    repo: str | None = None,
) -> DecomposeResult | str:
    """Plan + create. Returns DecomposeResult or error string."""
    plan, err = plan_decompose(
        parent_id=parent_id,
        from_brief=from_brief,
        notes=notes,
        provider=provider,
        model=model,
        from_linear=from_linear,
        linear_state_types=linear_state_types,
        repo=repo,
    )
    if err:
        return err
    assert plan is not None

    # Check existing children
    if parent_id:
        existing = _existing_children(plan.parent_id)
        if existing and not force:
            return (
                f"parent {plan.parent_id} already has {len(existing)} children; "
                "use --force to append anyway"
            )

    if dry_run:
        return DecomposeResult(plan=plan, created=[])

    # Create in topological order
    created: list[CreatedTicket] = []
    slug_to_id: dict[str, str] = {}
    for slug in plan.topo_order:
        ticket = next(t for t in plan.tickets if t.slug == slug)
        dep_ids = [slug_to_id[d] for d in ticket.depends_on if d in slug_to_id]
        try:
            record = split_demand(
                plan.parent_id,
                brief=ticket.brief,
                depends_on=dep_ids or None,
                repo=repo,  # None → inherits parent's repo (see split_demand)
            )
        except Exception as exc:
            return f"failed creating {slug}: {exc}"
        slug_to_id[slug] = record["id"]
        created.append(
            CreatedTicket(
                slug=slug,
                demand_id=record["id"],
                brief=record["brief"],
                depends_on_ids=dep_ids,
            )
        )
    # Mark the parent as a decomposed grouping node so the swarm does
    # NOT spawn a worker on it (children carry the real work).
    if created:
        from hermes_cli.workgraph import mark_decomposed
        mark_decomposed(plan.parent_id, child_count=len(created))
    return DecomposeResult(plan=plan, created=created)
