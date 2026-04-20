"""PR watcher for the workgraph swarm.

A long-lived process that monitors all open PRs created by workgraph
workers and spawns fix-demands when CI fails. Workers push a PR and move
on; this watcher handles the CI lifecycle.

Design:
  - Polls `gh pr list` every POLL_INTERVAL_S seconds.
  - Identifies PRs created by workgraph workers (branch pattern or
    resolution text on resolved demands).
  - For each PR with failing checks, creates a "fix-ci" demand that the
    swarm picks up. The spawned fixer worker checks out the EXISTING
    branch (not a new worktree) and pushes fixes.
  - For each PR that's merged, can optionally clean up stale worktrees.
  - Deduplicates: won't create a second fix-demand if one already exists
    for the same PR.

Usage:
  # From the swarm tmux or a dedicated session:
  python3 -m hermes_cli.workgraph_pr_watcher

  # Or via hermes CLI (once wired):
  hermes wg-pr-watch
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

POLL_INTERVAL_S = int(os.environ.get("WG_PR_WATCH_INTERVAL", "60"))
REPO = os.environ.get("WG_PR_WATCH_REPO", "")  # e.g. "Shoreline-Medical-Admin/shoreline-web"


@dataclass
class PRStatus:
    number: int
    title: str
    branch: str
    url: str
    state: str          # OPEN, MERGED, CLOSED
    is_draft: bool
    check_status: str   # pass, fail, pending, unknown
    failing_checks: list[str]
    review_decision: str | None  # APPROVED, CHANGES_REQUESTED, REVIEW_REQUIRED, None
    mergeable: str      # MERGEABLE, CONFLICTING, UNKNOWN


def _gh(*args: str, timeout: float = 30.0) -> tuple[int, str]:
    """Run a gh CLI command. Returns (exit_code, stdout)."""
    try:
        p = subprocess.run(
            ["gh", *args],
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        return p.returncode, (p.stdout or "").strip()
    except Exception as exc:
        return 255, str(exc)


def _refresh_mergeable(pr_number: int, repo: str | None = None) -> str:
    """Force GitHub to compute fresh mergeability for a single PR.

    `gh pr list` returns cached/stale mergeable values. `gh pr view` forces
    a fresh computation. We only call this for PRs where the bulk list
    returned UNKNOWN.
    """
    cmd = ["pr", "view", str(pr_number), "--json", "mergeable"]
    if repo:
        cmd += ["--repo", repo]
    rc, out = _gh(*cmd, timeout=15)
    if rc != 0:
        return "UNKNOWN"
    try:
        return (json.loads(out).get("mergeable") or "UNKNOWN").upper()
    except Exception:
        return "UNKNOWN"


def list_open_prs(repo: str | None = None) -> list[PRStatus]:
    """Fetch all open PRs with their check status and mergeable state."""
    cmd = ["pr", "list", "--state", "open", "--limit", "100",
           "--json", "number,title,headRefName,url,state,isDraft,statusCheckRollup,reviewDecision,mergeable"]
    if repo:
        cmd += ["--repo", repo]
    rc, out = _gh(*cmd)
    if rc != 0:
        logger.warning("gh pr list failed (rc=%d): %s", rc, out[:200])
        return []
    try:
        prs = json.loads(out)
    except Exception:
        return []
    result: list[PRStatus] = []
    for pr in prs:
        checks = pr.get("statusCheckRollup") or []
        failing = []
        any_pending = False
        all_pass = True
        for check in checks:
            conclusion = (check.get("conclusion") or "").upper()
            status = (check.get("status") or "").upper()
            name = check.get("name") or "?"
            if status != "COMPLETED":
                any_pending = True
                all_pass = False
            elif conclusion not in ("SUCCESS", "NEUTRAL", "SKIPPED"):
                failing.append(name)
                all_pass = False
        if failing:
            check_status = "fail"
        elif any_pending:
            check_status = "pending"
        elif all_pass and checks:
            check_status = "pass"
        else:
            check_status = "unknown"
        mergeable = (pr.get("mergeable") or "UNKNOWN").upper()
        pr_number = pr["number"]
        # GitHub's bulk list endpoint caches mergeability. For UNKNOWN
        # values, force a fresh check via per-PR gh pr view.
        if mergeable == "UNKNOWN" and not bool(pr.get("isDraft")):
            mergeable = _refresh_mergeable(pr_number, repo)
        result.append(PRStatus(
            number=pr_number,
            title=pr.get("title") or "",
            branch=pr.get("headRefName") or "",
            url=pr.get("url") or "",
            state=pr.get("state") or "OPEN",
            is_draft=bool(pr.get("isDraft")),
            check_status=check_status,
            failing_checks=failing,
            review_decision=pr.get("reviewDecision"),
            mergeable=mergeable,
        ))
    return result


def is_workgraph_pr(pr: PRStatus) -> bool:
    """Heuristic: is this PR something our system should manage?

    Intentionally broad — we'd rather nudge a PR that turns out to be
    human-managed than miss one that needs attention. Matches:
      1. Any demand resolution mentioning this PR number/URL
      2. Any workgraph session snapshot whose branch matches the PR branch
      3. A tmux session named wts-PR-<number>
      4. Branch is a 3-word slug (wts name generation pattern)
      5. Branch starts with feature/sma- (Linear ticket convention)
    """
    from hermes_cli.workgraph import list_demands
    branch = pr.branch
    pr_num = str(pr.number)

    # 1. Demand resolution mentions this PR
    pr_ref = f"#{pr.number}"
    pr_ref_long = f"PR #{pr.number}"
    pr_ref_dash = f"PR-{pr.number}"
    for d in list_demands():
        resolution = d.get("resolution") or ""
        if any(ref in resolution for ref in (pr_ref, pr_ref_long, pr_ref_dash, pr.url)):
            return True

    # 2. Workgraph session snapshot branch matches
    sessions = _list_wts_sessions()
    for sess_name, sess_branch in sessions.items():
        if sess_branch == branch:
            return True
        if f"PR-{pr_num}" in sess_name:
            return True

    # 3. Branch is a 3-word slug (wts auto-generated)
    parts = branch.split("-")
    if len(parts) == 3 and all(p.isalpha() for p in parts):
        return True

    # 4. Branch follows the Linear ticket convention from wts workers
    if branch.startswith("feature/sma-") or branch.startswith("sma-"):
        return True

    return False


def find_existing_fix_demand(pr_number: int) -> dict | None:
    """Check if a fix-ci demand already exists for this PR."""
    from hermes_cli.workgraph import list_demands
    tag = f"fix-ci:pr-{pr_number}"
    for d in list_demands():
        if tag in d.get("tags", []) and d["status"] in ("open", "claimed"):
            return d
    return None


def create_fix_demand(pr: PRStatus, local_repo: str | None = None) -> dict | None:
    """Create a demand to fix CI on a failing PR.

    `local_repo` is the LOCAL checkout name (e.g. 'shoreline'), NOT the
    GitHub owner/repo. Defaults to DEFAULT_REPO.
    """
    from hermes_cli.workgraph import create_demand, DEFAULT_REPO

    if find_existing_fix_demand(pr.number):
        logger.info("fix-ci demand already exists for PR #%d, skipping", pr.number)
        return None

    failing_str = ", ".join(pr.failing_checks[:5])
    brief = (
        f"Fix CI on PR #{pr.number} ({pr.branch}): "
        f"failing checks: {failing_str}. "
        f"Check out the EXISTING branch '{pr.branch}' (do NOT create a new branch). "
        f"Run the failing checks locally, diagnose, fix, commit, and push to the same branch. "
        f"The PR will re-run CI automatically."
    )
    return create_demand(
        brief=brief,
        tags=[f"fix-ci:pr-{pr.number}", "auto-fix-ci"],
        notes=f"PR URL: {pr.url}\nFailing: {failing_str}",
        repo=local_repo or DEFAULT_REPO,
    )


def find_existing_review_demand(pr_number: int) -> dict | None:
    """Check if a review-response demand already exists for this PR."""
    from hermes_cli.workgraph import list_demands
    tag = f"fix-review:pr-{pr_number}"
    for d in list_demands():
        if tag in d.get("tags", []) and d["status"] in ("open", "claimed"):
            return d
    return None


def create_review_demand(pr: PRStatus, local_repo: str | None = None) -> dict | None:
    """Create a demand to address review feedback on a PR.

    `local_repo` is the LOCAL checkout name (e.g. 'shoreline'), NOT the
    GitHub owner/repo. Defaults to DEFAULT_REPO.
    """
    from hermes_cli.workgraph import create_demand, DEFAULT_REPO

    if find_existing_review_demand(pr.number):
        logger.info("review-response demand already exists for PR #%d, skipping", pr.number)
        return None

    brief = (
        f"Address code review feedback on PR #{pr.number} ({pr.branch}): "
        f"reviewers have requested changes. "
        f"Check out the EXISTING branch '{pr.branch}' (do NOT create a new branch). "
        f"Run `gh pr view {pr.number} --comments` to read the review comments. "
        f"Address each comment, commit, and push to the same branch."
    )
    return create_demand(
        brief=brief,
        tags=[f"fix-review:pr-{pr.number}", "auto-fix-review"],
        notes=f"PR URL: {pr.url}\nReview decision: {pr.review_decision}",
        repo=local_repo or DEFAULT_REPO,
    )


def find_existing_conflict_demand(pr_number: int) -> dict | None:
    """Check if a conflict-resolution demand already exists for this PR."""
    from hermes_cli.workgraph import list_demands
    tag = f"fix-conflicts:pr-{pr_number}"
    for d in list_demands():
        if tag in d.get("tags", []) and d["status"] in ("open", "claimed"):
            return d
    return None


def create_conflict_demand(pr: PRStatus, local_repo: str | None = None) -> dict | None:
    """Create a demand to resolve merge conflicts on a PR."""
    from hermes_cli.workgraph import create_demand, DEFAULT_REPO

    if find_existing_conflict_demand(pr.number):
        return None

    brief = (
        f"Fix merge conflicts on PR #{pr.number} ({pr.branch}): "
        f"the PR has conflicts with main. "
        f"Check out the EXISTING branch '{pr.branch}' (do NOT create a new branch). "
        f"Run `git fetch origin && git rebase origin/main`, resolve conflicts, "
        f"then `git push --force-with-lease`."
    )
    return create_demand(
        brief=brief,
        tags=[f"fix-conflicts:pr-{pr.number}", "auto-fix-conflicts"],
        notes=f"PR URL: {pr.url}\nmergeable: {pr.mergeable}",
        repo=local_repo or DEFAULT_REPO,
    )


def scan_and_create_fixes(
    github_repo: str | None = None,
    local_repo: str | None = None,
) -> list[dict]:
    """One scan pass: list PRs, find CI failures + review requests, create demands.

    `github_repo` is passed to `gh pr list --repo` (e.g. 'Shoreline-Medical-Admin/shoreline-web').
    `local_repo` is the LOCAL checkout name for demand routing (e.g. 'shoreline').
    They are intentionally separate: GitHub identifies PRs, local_repo routes workers.
    """
    prs = list_open_prs(github_repo)
    created: list[dict] = []
    for pr in prs:
        if pr.is_draft:
            continue
        if not is_workgraph_pr(pr):
            continue
        # CI failures → fix-ci demand
        if pr.check_status == "fail":
            demand = create_fix_demand(pr, local_repo=local_repo)
            if demand:
                logger.info(
                    "created fix-ci demand %s for PR #%d (%s)",
                    demand["id"], pr.number, ", ".join(pr.failing_checks[:3]),
                )
                created.append(demand)
        # Review changes requested → fix-review demand
        if pr.review_decision == "CHANGES_REQUESTED":
            demand = create_review_demand(pr, local_repo=local_repo)
            if demand:
                logger.info(
                    "created fix-review demand %s for PR #%d",
                    demand["id"], pr.number,
                )
                created.append(demand)
    return created


def print_pr_status(repo: str | None = None) -> None:
    """Print a summary table of all open workgraph PRs."""
    prs = list_open_prs(repo)
    wg_prs = [pr for pr in prs if is_workgraph_pr(pr)]
    if not wg_prs:
        print("No open workgraph PRs found.")
        return
    print("%-6s %-12s %-10s %-8s %-25s %s" % (
        "PR", "CI", "merge", "review", "branch", "title",
    ))
    print("-" * 100)
    for pr in sorted(wg_prs, key=lambda p: p.number):
        failing_str = ", ".join(pr.failing_checks[:2]) if pr.failing_checks else ""
        review = (pr.review_decision or "-")[:8]
        merge = "CONFLICT" if pr.mergeable == "CONFLICTING" else "ok" if pr.mergeable == "MERGEABLE" else "?"
        ci = pr.check_status
        if failing_str:
            ci = f"FAIL:{failing_str[:15]}"
        print("%-6s %-12s %-10s %-8s %-25s %s" % (
            f"#{pr.number}",
            ci,
            merge,
            review,
            pr.branch[:25],
            pr.title[:40],
        ))


# ---------------------------------------------------------------------------
# Session matching: find the tmux session that owns a PR branch
# ---------------------------------------------------------------------------

def _list_wts_sessions() -> dict[str, str]:
    """Return {session_name: branch_or_slug} for all live wts-* tmux sessions."""
    import pathlib
    result: dict[str, str] = {}
    # Pull branch info from workgraph snapshots
    snap_dir = pathlib.Path.home() / ".pi/agent/workgraph/sessions"
    if snap_dir.exists():
        for p in snap_dir.glob("*.json"):
            try:
                s = json.loads(p.read_text())
                result[s["id"]] = s.get("branch") or s["id"]
            except Exception:
                pass
    # Also check live tmux sessions not in snapshots
    for sock in ("vm", None):
        cmd = ["tmux"] + (["-L", sock] if sock else []) + ["list-sessions", "-F", "#S"]
        try:
            out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, text=True, timeout=2)
            for line in out.splitlines():
                name = line.strip()
                if name.startswith("wts-") and name not in result:
                    result[name] = name
        except Exception:
            pass
    return result


def find_session_for_pr(pr: PRStatus) -> tuple[str | None, str]:
    """Find a live tmux session that has the PR's branch checked out.

    Returns (session_name_or_None, match_reason).

    Matches by:
      1. Session named wts-PR-<number>*
      2. Session whose snapshot branch matches the PR branch
      3. Session named after the PR's branch slug
    """
    sessions = _list_wts_sessions()
    pr_num = str(pr.number)

    # Also check what's actually live in tmux
    live_sessions: set[str] = set()
    for sock in ("vm", None):
        cmd = ["tmux"] + (["-L", sock] if sock else []) + ["list-sessions", "-F", "#S"]
        try:
            out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, text=True, timeout=2)
            for l in out.splitlines():
                live_sessions.add(l.strip())
        except Exception:
            pass

    for sess_name, branch in sessions.items():
        matched = False
        reason = ""
        if f"PR-{pr_num}" in sess_name:
            matched = True
            reason = f"session name contains PR-{pr_num}"
        elif branch == pr.branch:
            matched = True
            reason = f"snapshot branch matches ({branch})"
        elif sess_name.replace("wts-", "") and sess_name.replace("wts-", "") in pr.branch:
            matched = True
            reason = f"slug '{sess_name}' found in branch '{pr.branch}'"

        if matched:
            if sess_name in live_sessions:
                return sess_name, reason
            else:
                logger.info(
                    "PR #%d: matched %s (%s) but session NOT in live tmux",
                    pr.number, sess_name, reason,
                )
                # Don't return a dead session — fall through to demand creation
                continue
    return None, "no matching session found"


def nudge_session_for_pr(pr: PRStatus) -> tuple[str | None, str]:
    """Find the session owning this PR and nudge it with an appropriate message.

    Returns (session_name_or_None, action_description).
    """
    from hermes_cli.workgraph import nudge_tmux_pane

    session, match_reason = find_session_for_pr(pr)
    if not session:
        return None, f"no live session ({match_reason})"

    parts = []
    if pr.check_status == "fail":
        failing_str = ", ".join(pr.failing_checks[:3])
        parts.append(
            f"CI is failing on your PR #{pr.number}: {failing_str}. "
            f"Run `gh pr checks {pr.number}` to see details, diagnose the failures, "
            f"fix the code, and push."
        )
    if pr.review_decision == "CHANGES_REQUESTED":
        parts.append(
            f"Reviewers have requested changes on PR #{pr.number}. "
            f"Run `gh pr view {pr.number} --comments` to read the feedback, "
            f"address each comment, commit, and push."
        )
    if pr.mergeable == "CONFLICTING":
        parts.append(
            f"PR #{pr.number} has merge conflicts with main. "
            f"Run `git fetch origin && git rebase origin/main`, resolve conflicts, "
            f"then `git push --force-with-lease`."
        )
    if not parts:
        return session, "nothing to nudge"

    msg = " ".join(parts) + " Do not wait for human feedback."
    nudged = nudge_tmux_pane(session, msg)
    if nudged:
        return session, f"nudged {session} ({match_reason})"
    else:
        # Nudge failed — session may be dead/renamed. Return None so
        # the caller falls back to creating a demand.
        return None, f"nudge failed for {session} ({match_reason}) — will create demand instead"


# ---------------------------------------------------------------------------
# Main loop: prefer nudging existing sessions, fall back to demands
# ---------------------------------------------------------------------------


def scan_and_act(
    github_repo: str | None = None,
    local_repo: str | None = None,
) -> list[str]:
    """One scan pass: for each PR needing attention, nudge or create demand.

    Strategy:
      1. If a live session owns the PR branch → nudge it directly.
      2. If no session found → create a fix/review demand for the swarm.
    """
    prs = list_open_prs(github_repo)
    actions: list[str] = []
    for pr in prs:
        if pr.is_draft:
            continue
        if not is_workgraph_pr(pr):
            continue
        needs_action = (
            pr.check_status == "fail"
            or pr.review_decision == "CHANGES_REQUESTED"
            or pr.mergeable == "CONFLICTING"
        )
        if not needs_action:
            continue

        # Try nudging an existing session first
        session, action = nudge_session_for_pr(pr)
        actions.append(f"PR #{pr.number}: {action}")
        if not session:
            # No live session or nudge failed → create a demand for the swarm
            if pr.check_status == "fail":
                d = create_fix_demand(pr, local_repo=local_repo)
                if d:
                    actions.append(f"PR #{pr.number}: created fix-ci demand {d['id']}")
            if pr.review_decision == "CHANGES_REQUESTED":
                d = create_review_demand(pr, local_repo=local_repo)
                if d:
                    actions.append(f"PR #{pr.number}: created fix-review demand {d['id']}")
            if pr.mergeable == "CONFLICTING":
                d = create_conflict_demand(pr, local_repo=local_repo)
                if d:
                    actions.append(f"PR #{pr.number}: created fix-conflicts demand {d['id']}")
    return actions


def reap_merged_workers(github_repo: str | None = None) -> list[str]:
    """Find workers whose PRs are merged or closed and hard-teardown them.

    Scans all live wts-* sessions, matches them to PRs, and if the PR is
    MERGED or CLOSED, runs `hermes wg-teardown --hard --name <slug> --force`
    to clean up the worktree and tmux session.

    Returns list of actions taken.
    """
    prs = list_open_prs(github_repo)  # only gets OPEN prs
    # We need to also check merged/closed PRs for our workers.
    # Use gh pr list --state all to find recently merged/closed ones.
    all_pr_cmd = ["pr", "list", "--state", "all", "--limit", "50",
                  "--json", "number,headRefName,state,mergedAt"]
    if github_repo:
        all_pr_cmd += ["--repo", github_repo]
    rc, out = _gh(*all_pr_cmd)
    if rc != 0:
        return []
    try:
        all_prs = json.loads(out)
    except Exception:
        return []

    # Build branch→state map for merged/closed PRs
    settled: dict[str, dict] = {}  # branch → {state, number, mergedAt}
    for pr in all_prs:
        state = (pr.get("state") or "").upper()
        if state in ("MERGED", "CLOSED"):
            branch = pr.get("headRefName") or ""
            if branch:
                settled[branch] = pr

    # Check each live wts session
    sessions = _list_wts_sessions()
    actions: list[str] = []
    for sess_name, branch in sessions.items():
        if not sess_name.startswith("wts-"):
            continue
        # Check if this session's branch has a merged/closed PR
        pr_info = settled.get(branch)
        if not pr_info:
            # Also check if session name contains a PR number that's settled
            for b, info in settled.items():
                if b in sess_name or str(info.get("number", "")) in sess_name:
                    pr_info = info
                    break
        if not pr_info:
            continue

        state = (pr_info.get("state") or "").upper()
        pr_num = pr_info.get("number", "?")
        slug = sess_name.replace("wts-", "", 1)

        # Hard teardown via subprocess (we're not inside the worker's tmux)
        try:
            p = subprocess.run(
                ["hermes", "wg-teardown", "--hard", "--force", "--name", slug],
                text=True, capture_output=True, timeout=30,
            )
            if p.returncode == 0:
                actions.append(f"reaped {sess_name} (PR #{pr_num} {state})")
            else:
                actions.append(f"reap failed for {sess_name}: {(p.stderr or p.stdout or '')[:100]}")
        except Exception as exc:
            actions.append(f"reap error for {sess_name}: {exc}")
    return actions


def run_watcher(
    github_repo: str | None = None,
    local_repo: str | None = None,
    interval: float | None = None,
) -> None:
    """Main loop: poll PRs, nudge or create demands, reap merged, sleep, repeat."""
    poll_s = interval if interval is not None else POLL_INTERVAL_S
    effective_github = github_repo or REPO or None
    from hermes_cli.workgraph import DEFAULT_REPO
    effective_local = local_repo or DEFAULT_REPO
    print(f"[pr-watcher] monitoring PRs (github={effective_github}, local_repo={effective_local}, interval={poll_s}s)", flush=True)

    while True:
        ts = time.strftime("%H:%M:%S")
        try:
            actions = scan_and_act(github_repo=effective_github, local_repo=effective_local)
            # Reap workers whose PRs are merged/closed
            reaped = reap_merged_workers(github_repo=effective_github)
            all_actions = actions + reaped
            if all_actions:
                for a in all_actions:
                    print(f"[{ts}] {a}", flush=True)
            else:
                prs = list_open_prs(effective_github)
                wg_prs = [pr for pr in prs if is_workgraph_pr(pr)]
                failing = sum(1 for p in wg_prs if p.check_status == "fail")
                passing = sum(1 for p in wg_prs if p.check_status == "pass")
                pending = sum(1 for p in wg_prs if p.check_status == "pending")
                reviews = sum(1 for p in wg_prs if p.review_decision == "CHANGES_REQUESTED")
                print(f"[{ts}] {len(wg_prs)} PRs: {passing} green, {pending} pending, {failing} CI-fail, {reviews} changes-requested", flush=True)
        except Exception as exc:
            print(f"[{ts}] error: {exc}", flush=True)
        time.sleep(poll_s)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Workgraph PR watcher")
    parser.add_argument("--repo", default=None, help="GitHub repo (owner/name)")
    parser.add_argument("--interval", type=int, default=None, help="Poll interval in seconds")
    parser.add_argument("--once", action="store_true", help="Single scan, then exit")
    parser.add_argument("--status", action="store_true", help="Print PR status table and exit")
    args = parser.parse_args()

    if args.status:
        print_pr_status(args.repo)
    elif args.once:
        created = scan_and_create_fixes(args.repo)
        for d in created:
            print(f"created: {d['id']} {d['brief'][:80]}")
        if not created:
            print("no new fix demands needed")
    else:
        run_watcher(repo=args.repo, interval=args.interval)
