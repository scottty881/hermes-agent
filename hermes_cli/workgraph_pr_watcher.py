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


def list_open_prs(repo: str | None = None) -> list[PRStatus]:
    """Fetch all open PRs with their check status."""
    cmd = ["pr", "list", "--state", "open", "--limit", "100",
           "--json", "number,title,headRefName,url,state,isDraft,statusCheckRollup,reviewDecision"]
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
        result.append(PRStatus(
            number=pr["number"],
            title=pr.get("title") or "",
            branch=pr.get("headRefName") or "",
            url=pr.get("url") or "",
            state=pr.get("state") or "OPEN",
            is_draft=bool(pr.get("isDraft")),
            check_status=check_status,
            failing_checks=failing,
            review_decision=pr.get("reviewDecision"),
        ))
    return result


def is_workgraph_pr(pr: PRStatus) -> bool:
    """Heuristic: was this PR created by a workgraph worker?

    Checks if the branch name matches known wts patterns, or if any
    resolved demand references this PR number.
    """
    from hermes_cli.workgraph import list_demands
    # Branch-name heuristic: wts-generated branches are 3-word slugs
    # (e.g. "volt-brim-chief") or feature/sma-* patterns from workers
    # that renamed their branches.
    branch = pr.branch
    # Check if any resolved demand mentions this PR
    pr_ref = f"#{pr.number}"
    pr_ref_long = f"PR #{pr.number}"
    pr_ref_dash = f"PR-{pr.number}"
    for d in list_demands():
        resolution = d.get("resolution") or ""
        if any(ref in resolution for ref in (pr_ref, pr_ref_long, pr_ref_dash, pr.url)):
            return True
    # Branch heuristic: 3-word slug pattern from wts name generation
    parts = branch.split("-")
    if len(parts) == 3 and all(p.isalpha() for p in parts):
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
    print("%-6s %-12s %-30s %-8s %-20s %s" % (
        "PR", "CI", "branch", "review", "failing", "title",
    ))
    print("-" * 110)
    for pr in sorted(wg_prs, key=lambda p: p.number):
        failing_str = ", ".join(pr.failing_checks[:3]) if pr.failing_checks else "-"
        review = pr.review_decision or "-"
        print("%-6s %-12s %-30s %-8s %-20s %s" % (
            f"#{pr.number}",
            pr.check_status,
            pr.branch[:30],
            review[:8],
            failing_str[:20],
            pr.title[:40],
        ))


def run_watcher(
    github_repo: str | None = None,
    local_repo: str | None = None,
    interval: float | None = None,
) -> None:
    """Main loop: poll PRs, create fix demands, sleep, repeat."""
    poll_s = interval if interval is not None else POLL_INTERVAL_S
    effective_github = github_repo or REPO or None
    from hermes_cli.workgraph import DEFAULT_REPO
    effective_local = local_repo or DEFAULT_REPO
    logger.info("PR watcher started (github=%s, local=%s, interval=%ds)",
                effective_github, effective_local, poll_s)
    print(f"[pr-watcher] monitoring PRs (github={effective_github}, local_repo={effective_local}, interval={poll_s}s)")

    while True:
        try:
            created = scan_and_create_fixes(github_repo=effective_github, local_repo=effective_local)
            if created:
                for d in created:
                    print(f"[pr-watcher] created demand {d['id']}: {d['brief'][:80]}")
            else:
                prs = list_open_prs(effective_github)
                wg_prs = [pr for pr in prs if is_workgraph_pr(pr)]
                failing = sum(1 for p in wg_prs if p.check_status == "fail")
                passing = sum(1 for p in wg_prs if p.check_status == "pass")
                pending = sum(1 for p in wg_prs if p.check_status == "pending")
                reviews = sum(1 for p in wg_prs if p.review_decision == "CHANGES_REQUESTED")
                ts = time.strftime("%H:%M:%S")
                print(f"[{ts}] {len(wg_prs)} PRs: {passing} green, {pending} pending, {failing} CI-fail, {reviews} changes-requested")
        except Exception as exc:
            logger.exception("PR watcher scan error: %s", exc)
            print(f"[pr-watcher] error: {exc}")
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
