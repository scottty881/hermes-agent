/**
 * hermes-request extension
 *
 * When a pi session starts in a directory that contains `.hermes-request.txt`,
 * inject the file contents into the first user-submitted prompt so the agent
 * acts on it. Used by the hermes workgraph spawner to hand work off to a
 * freshly-launched worker, and by `/wg-ask` to queue a request for a running
 * worker.
 *
 * Mechanism: the `input` event fires when a user prompt is submitted, before
 * skill/template expansion and before the agent starts streaming. We:
 *   1. rename `.hermes-request.txt` -> `.hermes-request.txt.consumed` (atomic,
 *      so concurrent or duplicate fires cannot double-inject)
 *   2. read the content
 *   3. return `{ action: "transform", text: "<file-content>\n\n<user-text>" }`
 *   4. on success, unlink the `.consumed` sentinel
 *
 * Skips `source === "extension"` to avoid a feedback loop if anything ever
 * wraps sendUserMessage through us.
 */
import type { ExtensionAPI } from "@mariozechner/pi-coding-agent";
import { existsSync, readFileSync, renameSync, unlinkSync } from "node:fs";
import { join } from "node:path";

const REQUEST_FILE = ".hermes-request.txt";
const DEBUG = process.env.HERMES_REQUEST_DEBUG === "1";

function log(msg: string) {
  if (DEBUG) process.stderr.write(`[hermes-request] ${msg}\n`);
}

export default function hermesRequest(pi: ExtensionAPI) {
  log(`loaded in cwd=${process.cwd()}`);

  pi.on("input", async (event, ctx) => {
    // Don't recursively transform messages we (or other extensions) injected.
    if (event.source === "extension") return { action: "continue" };

    const path = join(process.cwd(), REQUEST_FILE);
    if (!existsSync(path)) return { action: "continue" };

    // Atomically claim the file. If another concurrent input handler is
    // racing us (unlikely, but safe), only one rename wins; the other returns
    // continue.
    const consumedPath = `${path}.consumed`;
    try {
      renameSync(path, consumedPath);
    } catch {
      return { action: "continue" };
    }

    let body: string;
    try {
      body = readFileSync(consumedPath, "utf-8").trim();
    } catch (err) {
      ctx.ui.notify(
        `hermes-request: could not read ${REQUEST_FILE}: ${(err as Error).message}`,
        "warning",
      );
      return { action: "continue" };
    }

    // Clean up the sentinel. If this fails we just leave a stray file; not fatal.
    try {
      unlinkSync(consumedPath);
    } catch {
      /* ignore */
    }

    if (!body) {
      log(`empty ${REQUEST_FILE}, nothing to inject`);
      return { action: "continue" };
    }

    const userText = event.text ?? "";
    const combined = userText.trim() ? `${body}\n\n---\n\n${userText}` : body;
    log(`injecting ${REQUEST_FILE} (len=${body.length}); wrapping userText (len=${userText.length})`);
    ctx.ui.notify(`hermes-request: merged ${REQUEST_FILE} into prompt`, "info");

    return { action: "transform", text: combined };
  });

  pi.registerCommand("hermes-request-status", {
    description: "Show whether a .hermes-request.txt exists in cwd",
    handler: async (_args, ctx) => {
      const path = join(process.cwd(), REQUEST_FILE);
      if (existsSync(path)) {
        let preview = "";
        try {
          preview = readFileSync(path, "utf-8").slice(0, 200);
        } catch {
          /* ignore */
        }
        ctx.ui.notify(`${REQUEST_FILE} present: ${preview.replace(/\n/g, " ")}`, "info");
      } else {
        ctx.ui.notify(`no ${REQUEST_FILE} in ${process.cwd()}`, "info");
      }
    },
  });
}
