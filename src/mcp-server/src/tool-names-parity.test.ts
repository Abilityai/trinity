/**
 * trinity-enterprise#1859 — the agent server records a call made through
 * `call_tool` under the tool it names only when that name is a registered tool
 * (`docker/base-image/agent_server/services/trinity_tool_names.py`, a vendored
 * copy: the agent image cannot read this server's source). This holds the copy
 * to `createServer()`'s registered tools.
 *
 * Runner: node:test → `node --import tsx --test src/*.test.ts`.
 */
import { strict as assert } from "node:assert";
import { readFileSync } from "node:fs";
import { it } from "node:test";

import { createServer } from "./server.js";

it("the agent server's vendored tool names equal the registered tools", async () => {
  const { builtinToolNames } = await createServer({
    trinityApiUrl: "http://127.0.0.1:1", requireApiKey: true, port: 0, inlineAuthEnabled: true,
  });
  const text = readFileSync(
    new URL("../../../docker/base-image/agent_server/services/trinity_tool_names.py", import.meta.url), "utf8");
  const vendored = new Set([...text.matchAll(/^\s+"([A-Za-z0-9_-]+)",$/gm)].map((m) => m[1]));
  assert.deepEqual([...vendored].sort(), [...builtinToolNames].sort(),
    "regenerate docker/base-image/agent_server/services/trinity_tool_names.py from createServer()");
});
