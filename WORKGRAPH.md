# Workgraph — Autonomous Worker Fleet

This repo contains a workgraph system that manages a fleet of autonomous
coding workers. You (the hermes agent) are the **supervisor**. You can
create work, decompose projects, monitor workers, and manage the fleet.

## Quick reference

### Creating work

```
/wg-demand add <brief>                    # create a demand (default repo: shoreline)
/wg-demand add --repo hermes-agent <brief>  # create in a different repo
/wg-demand split <parent-id> <brief>      # create a child demand
/wg-decompose --from-linear <url>         # import a Linear project as parent + children
/wg-decompose --from-brief <text>         # LLM-decompose a brief into children
```

### Monitoring

```
/wg-demand list                           # table of all demands
/wg-demand tree                           # parent/child tree view
/workgraph                                # session snapshots (all wts workers)
/workgraph-attention                      # blocked / stale / review / active buckets
```

From shell (also works via your bash tool):
```bash
hermes wg-status                          # unified workers × demands × swarm view
hermes wg-show D-<id>                     # print demand JSON
hermes wg-pr-watch --status --repo Shoreline-Medical-Admin/shoreline-web  # PR CI + review state
```

### Swarm control

```
/wg-swarm on --cap 10                     # enable swarm with worker cap
/wg-swarm off                             # disable (workers finish but no new spawns)
/wg-swarm status                          # show enabled/cap/fleet-count
/wg-swarm tick                            # manually trigger one spawn cycle
```

The swarm runs as a background loop in `tmux -L vm -t workgraph-swarm`.
The PR watcher runs in `tmux -L vm -t pr-watcher`.

### Interacting with workers

```
/wg-send <session-id> <message>           # drop a .hermes-request.txt + tmux nudge
```

Or directly via bash:
```bash
tmux -L vm send-keys -t wts-<name> "your message" Enter
```

### Worker lifecycle (workers do this, not you)

Workers are spawned by the swarm and follow these steps automatically:
1. `hermes wg-claim D-<id>` — claim the demand
2. Do the work
3. `git add -A && git commit && git push && gh pr create` — push + PR
4. `hermes wg-resolve D-<id> 'summary'` — mark done
5. `hermes wg-teardown` — remove tmux + worktree + branch

### Cleanup

```bash
hermes wg-teardown --name <slug> --force  # kill a specific worker
hermes wg-status --reap                   # remove stale snapshots
```

To release a stuck claim (worker died without resolving):
```bash
python3 -c "from hermes_cli import workgraph as wg; wg.release_demand('D-<id>')"
```

### Demand states

- **open** — waiting for a worker
- **claimed** — a worker is actively working on it
- **resolved** — worker finished (check resolution for PR URL)
- **decomposed** — parent node; children track the real work

### Architecture

- Demands live at `~/agent/workgraph/demands/*.json`
- Worker sessions are `wts-*` tmux sessions on `-L vm`
- Default target repo: `$HERMES_DEFAULT_REPO` (currently `shoreline`)
- Workers spawn into `~/code/<repo>-<slug>` worktrees
- Session logs persist at `~/.pi/agent/sessions/` (survive teardown)

### PR watcher

A persistent process monitors all open PRs from workgraph workers.
When CI fails or reviewers request changes, it nudges the existing
worker session. If no session exists, it creates a demand for the swarm.

```bash
hermes wg-pr-watch --status --repo Shoreline-Medical-Admin/shoreline-web
hermes wg-pr-watch --once --repo Shoreline-Medical-Admin/shoreline-web
```
