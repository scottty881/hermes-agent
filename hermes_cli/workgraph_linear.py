"""Linear integration for the workgraph decomposer.

Pure-import path: fetch the issues in a Linear project and return them in a
shape the decomposer can feed into demand creation, skipping the LLM step.
"""

from __future__ import annotations

import json
import logging
import os
import re
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass

logger = logging.getLogger(__name__)

LINEAR_API_URL = "https://api.linear.app/graphql"

# Default states to import. done/canceled/duplicate are filtered out.
DEFAULT_STATE_TYPES = ("backlog", "unstarted", "started")

# Project URL shape: linear.app/<workspace>/project/<slug>-<id>
# The id is the 12-char trailing token after the last hyphen.
_PROJECT_URL_RE = re.compile(
    r"linear\.app/[^/]+/project/(?P<slug>[a-z0-9\-]+?)-(?P<id>[a-f0-9]{8,})/?",
    re.IGNORECASE,
)


def parse_project_ref(ref: str) -> tuple[str | None, str | None]:
    """Return (slug, id) from a Linear project URL, or (None, raw) if only id supplied."""
    ref = (ref or "").strip()
    if not ref:
        return None, None
    m = _PROJECT_URL_RE.search(ref)
    if m:
        return m.group("slug"), m.group("id")
    # assume caller passed a raw id / slug
    return None, ref


@dataclass
class LinearIssueRef:
    id: str           # GUID
    identifier: str   # SMA-1234
    title: str
    description: str | None
    state_name: str
    state_type: str
    priority: int
    priority_label: str
    url: str
    blocked_by_ids: list[str]  # list of Linear issue GUIDs this issue is blocked by


@dataclass
class LinearProjectSnapshot:
    id: str
    slug: str | None
    name: str
    description: str | None
    url: str
    issues: list[LinearIssueRef]


def _call_linear(query: str, variables: dict | None = None, timeout: float = 20.0) -> dict:
    # LINEAR_API_KEY may be either a real `lin_api_...` key or the secret-proxy
    # placeholder `{{shoreline:LINEAR_API_KEY}}`. In the placeholder case we
    # rely on the local mitmproxy (bound via $HTTPS_PROXY=127.0.0.1:17329)
    # to substitute the real value at request time. urllib.request picks up
    # HTTPS_PROXY automatically; we just need to skip cert verification
    # because the proxy uses a self-signed CA for its MITM TLS.
    api_key = os.environ.get("LINEAR_API_KEY")
    if not api_key:
        raise RuntimeError(
            "LINEAR_API_KEY not set. Either set it to a real `lin_api_...` key, "
            "or to the literal placeholder `{{shoreline:LINEAR_API_KEY}}` (the "
            "local secret proxy at $HTTPS_PROXY will substitute the real value)."
        )
    body = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
    req = urllib.request.Request(
        LINEAR_API_URL,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": api_key,
        },
        method="POST",
    )
    # Build a context that tolerates the MITM proxy's self-signed cert.
    # We only loosen this when $HTTPS_PROXY points at a local-loopback
    # address; otherwise fall back to strict verification.
    https_proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    is_local_proxy = any(
        marker in https_proxy
        for marker in ("127.0.0.1", "localhost", "::1")
    )
    if is_local_proxy:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    else:
        ctx = None  # use system default
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body_text = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Linear HTTP {exc.code}: {body_text[:400]}") from exc
    except Exception as exc:
        raise RuntimeError(f"Linear request failed: {exc}") from exc
    payload = json.loads(raw)
    if payload.get("errors"):
        raise RuntimeError(f"Linear GraphQL errors: {json.dumps(payload['errors'])[:400]}")
    return payload.get("data") or {}


# Linear caps query complexity at 10,000. Each issue + nested relations costs
# a lot; 250 issues * 50+50 relations = ~58k. Keep the page sizes conservative
# to stay well under the limit. If a project has more than PROJECT_ISSUE_PAGE
# issues we'll only see the first page — TODO: paginate for very large
# projects; MVP accepts the truncation.
_PROJECT_ISSUE_PAGE = 50
_PROJECT_RELATION_PAGE = 10

_PROJECT_QUERY = f"""
query ProjectByRef($id: String!) {{
  projectById: project(id: $id) {{
    id name slugId description url
    issues(first: {_PROJECT_ISSUE_PAGE}) {{
      nodes {{
        id identifier title description url priority priorityLabel updatedAt
        state {{ name type }}
        relations(first: {_PROJECT_RELATION_PAGE}) {{ nodes {{ type relatedIssue {{ id identifier }} }} }}
        inverseRelations(first: {_PROJECT_RELATION_PAGE}) {{ nodes {{ type issue {{ id identifier }} }} }}
      }}
    }}
  }}
}}
"""


_PROJECT_BY_SLUG_QUERY = f"""
query ProjectBySlug($slug: String!) {{
  projects(filter: {{ slugId: {{ eq: $slug }} }}, first: 1) {{
    nodes {{
      id name slugId description url
      issues(first: {_PROJECT_ISSUE_PAGE}) {{
        nodes {{
          id identifier title description url priority priorityLabel updatedAt
          state {{ name type }}
          relations(first: {_PROJECT_RELATION_PAGE}) {{ nodes {{ type relatedIssue {{ id identifier }} }} }}
          inverseRelations(first: {_PROJECT_RELATION_PAGE}) {{ nodes {{ type issue {{ id identifier }} }} }}
        }}
      }}
    }}
  }}
}}
"""


def fetch_project(ref: str) -> LinearProjectSnapshot:
    slug, pid = parse_project_ref(ref)
    data = None
    # Try by id first if we have a plausible id (GUID-shaped)
    if pid and len(pid) >= 8:
        try:
            data = _call_linear(_PROJECT_QUERY, {"id": pid})
            proj = (data or {}).get("projectById")
            if proj:
                return _to_snapshot(proj)
        except Exception as exc:
            logger.debug("project-by-id lookup failed: %s", exc)
    # Fall back to slug lookup
    slug_candidate = slug or pid
    if not slug_candidate:
        raise RuntimeError(f"could not parse Linear project ref: {ref!r}")
    data = _call_linear(_PROJECT_BY_SLUG_QUERY, {"slug": slug_candidate})
    nodes = ((data or {}).get("projects") or {}).get("nodes") or []
    if not nodes:
        raise RuntimeError(f"Linear project not found for ref: {ref!r}")
    return _to_snapshot(nodes[0])


def _to_snapshot(proj: dict) -> LinearProjectSnapshot:
    issues_raw = ((proj.get("issues") or {}).get("nodes")) or []
    issues: list[LinearIssueRef] = []
    for raw in issues_raw:
        state = raw.get("state") or {}
        state_type = (state.get("type") or "").lower()
        # Relation types: blocks, blocked_by, related, duplicate. We care about blocked_by.
        blocked_by: list[str] = []
        # Forward: this issue has relation records like {type: "blocks", relatedIssue: X}
        for rel in ((raw.get("relations") or {}).get("nodes")) or []:
            rel_type = (rel.get("type") or "").lower()
            related = rel.get("relatedIssue") or {}
            if rel_type == "blocked_by" and related.get("id"):
                blocked_by.append(related["id"])
        # Inverse: another issue has a "blocks" relation pointing at us (= we're blocked_by it).
        for rel in ((raw.get("inverseRelations") or {}).get("nodes")) or []:
            rel_type = (rel.get("type") or "").lower()
            other = rel.get("issue") or {}
            if rel_type == "blocks" and other.get("id"):
                blocked_by.append(other["id"])
        issues.append(
            LinearIssueRef(
                id=raw["id"],
                identifier=raw.get("identifier") or raw["id"],
                title=raw.get("title") or "",
                description=raw.get("description"),
                state_name=state.get("name") or "",
                state_type=state_type,
                priority=raw.get("priority") or 0,
                priority_label=raw.get("priorityLabel") or "",
                url=raw.get("url") or "",
                blocked_by_ids=sorted(set(blocked_by)),
            )
        )
    return LinearProjectSnapshot(
        id=proj["id"],
        slug=proj.get("slugId"),
        name=proj.get("name") or "",
        description=proj.get("description"),
        url=proj.get("url") or "",
        issues=issues,
    )


def select_open_issues(
    snapshot: LinearProjectSnapshot,
    *,
    state_types: tuple[str, ...] = DEFAULT_STATE_TYPES,
) -> list[LinearIssueRef]:
    allowed = {s.lower() for s in state_types}
    return [iss for iss in snapshot.issues if iss.state_type.lower() in allowed]


def snapshot_to_planned_tickets(
    snapshot: LinearProjectSnapshot,
    *,
    state_types: tuple[str, ...] = DEFAULT_STATE_TYPES,
) -> list[dict]:
    """Produce the dict-shape the decomposer validator accepts."""
    open_issues = select_open_issues(snapshot, state_types=state_types)
    # Map GUID -> identifier so dependencies resolve to slugs we actually create.
    id_to_ident = {iss.id: iss.identifier.lower() for iss in open_issues}
    planned: list[dict] = []
    for iss in open_issues:
        deps = [id_to_ident[b] for b in iss.blocked_by_ids if b in id_to_ident]
        planned.append(
            {
                "slug": iss.identifier.lower(),
                "brief": f"{iss.identifier}: {iss.title}".strip(),
                "depends_on": deps,
                "rationale": f"Linear issue {iss.identifier} ({iss.state_name}) — {iss.url}",
            }
        )
    return planned
