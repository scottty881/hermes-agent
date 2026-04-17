# pi-extensions

TypeScript extensions for the [pi coding agent](https://github.com/mariozechner/pi-coding-agent) that power hermes-agent's workgraph workers.

## Extensions

### `hermes-request.ts`

Hooks the `input` event on every user prompt. If the worker's cwd contains a
`.hermes-request.txt` file, the extension atomically consumes it and prepends
the contents to the user's prompt before the agent runs.

Used by:

- **`hermes_cli/workgraph_spawner.py`** — after `wts new` launches a worker,
  the spawner drops a `.hermes-request.txt` telling the worker to run
  `/wg-claim D-<id>` and the demand brief. This extension is what actually
  makes the worker pick it up on its first turn.
- **`/wg-ask` (`cli.py`)** — the supervisor drops a request into a running
  worker's cwd; the worker processes it on its next user prompt.

Without this extension, the `.hermes-request.txt` handoff is a no-op
(the file sits there and nothing reads it).

## Installation

pi auto-discovers extensions from `~/.pi/agent/extensions/*.ts`. The
supported pattern is a symlink:

```bash
ln -s /Users/scotttsuchiyama/code/hq/hermes-agent/pi-extensions/hermes-request.ts \
      ~/.pi/agent/extensions/hermes-request.ts
```

On the shoreline Lima VM the host path `/Users/scotttsuchiyama/code/hq/...`
is lima-mounted, so the same absolute symlink resolves in both environments.

## Debugging

Set `HERMES_REQUEST_DEBUG=1` to get `[hermes-request] …` trace lines on stderr.

Use the `/hermes-request-status` command (registered by the extension) inside
a pi session to check whether a `.hermes-request.txt` is currently pending
in cwd.
