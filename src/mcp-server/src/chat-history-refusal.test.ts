/**
 * trinity-enterprise#1844 — `get_chat_history` and `get_agent_logs` pass the
 * platform's refusal through, and say in their descriptions where an agent's
 * key may use them.
 *
 * Both tools return everything the target agent holds: every caller's chat
 * text, the raw log. The backend decides whose key may read that (an agent's
 * key: its own agent, or an agent of the same owner, other than the system
 * agent, that it may call or that it created, and no turn but its owner's
 * running on the calling agent) and answers 403 `owner_tier_path` otherwise.
 * Neither tool has logic of its own,
 * so this pins two things that must stay true:
 *
 *   - a refusal reaches the caller as a refusal, with the platform's code and
 *     sentence, and never as an empty or partial answer;
 *   - the description states the rule, because the calling agent reads it
 *     before it calls.
 *
 * Real fastmcp server + real StreamableHTTP client (the
 * `execution-read-turn.test.ts` shape). The backend stub answers the MCP
 * layer's own check ("may this agent call that one": yes) and then refuses
 * the read, which is exactly the case the backend rule exists for.
 *
 * Runner: node:test → `node --import tsx --test src/*.test.ts`.
 */
import { strict as assert } from "node:assert";
import { after, before, describe, it } from "node:test";
import { createServer as createHttpServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";

import { createServer } from "./server.js";

const REFUSAL = {
  code: "owner_tier_path",
  message:
    "This shows every user's activity on the agent, so only the agent's owner or an admin can open it. " +
    "Your own conversations are under chat history.",
};
const SECRET = "the owner's codeword";

// Where an agent's key reads at the owner's level (`agent_key_is_share_viewer`
// and `agent_may_reach`: a call permission or an agent it created; the system
// agent never counts as the owner's).
const WHERE =
  "on its own agent and on an agent of the same owner, other than the system agent, that it may call or that it created. ";
// On an agent that keeps each person's conversation apart (a pull pilot) the
// history route answers the caller's own conversation before the tier check:
// for an agent's key, its owner's. Everywhere else it refuses.
const HISTORY_SENTENCE =
  "An agent's key reads the whole conversation only " + WHERE +
  "On any other agent it gets at most its owner's own conversation, or a refusal; " +
  "while a turn that is not its owner's runs on the calling agent, it gets a refusal or an empty answer; " +
  "a run the calling agent started there stays readable with get_execution_result, unless the agent's key or name has changed since.";
const LOGS_SENTENCE = "An agent's key may read this only " + WHERE +
  "On any other agent, and while a turn that is not its owner's runs on the calling agent, the platform refuses it.";

describe("trinity-enterprise#1844 the shared-state tools pass a refusal through", () => {
  let backend: Server;
  let mcpServer: { stop: () => Promise<void> };
  let mcpUrl: URL;
  const seen: string[] = [];

  before(async () => {
    backend = createHttpServer((req, res) => {
      req.resume();
      req.on("end", () => {
        const send = (status: number, payload: unknown) => {
          res.writeHead(status, { "Content-Type": "application/json" });
          res.end(JSON.stringify(payload));
        };
        const url = req.url ?? "";
        if (url === "/api/mcp/validate") {
          return send(200, { valid: true, key_id: "k", user_id: "7", key_name: "agent-key", scope: "agent", agent_name: "atlas" });
        }
        seen.push(`${req.method} ${url}`);
        // The MCP layer's own check: atlas holds a call permission to both.
        if (url.startsWith("/api/agents/atlas/reach/")) return send(200, { reachable: true });
        // hermes belongs to another owner: the backend refuses the read.
        if (url === "/api/agents/hermes/chat/history") return send(403, { detail: REFUSAL });
        if (url.startsWith("/api/agents/hermes/logs")) return send(403, { detail: REFUSAL });
        // iris is an agent of the same owner: the read is answered.
        if (url === "/api/agents/iris/chat/history") {
          return send(200, [{ role: "user", content: SECRET, timestamp: "2026-12-21T10:00:00Z" }]);
        }
        if (url.startsWith("/api/agents/iris/logs")) return send(200, { logs: `line with ${SECRET}` });
        return send(404, { detail: "Not Found" });
      });
    });
    await new Promise<void>((r) => backend.listen(0, "127.0.0.1", () => r()));
    const backendPort = (backend.address() as AddressInfo).port;

    const probe = createHttpServer();
    await new Promise<void>((r) => probe.listen(0, "127.0.0.1", () => r()));
    const mcpPort = (probe.address() as AddressInfo).port;
    await new Promise<void>((r) => probe.close(() => r()));

    const { server } = await createServer({
      trinityApiUrl: `http://127.0.0.1:${backendPort}`,
      requireApiKey: true,
      port: mcpPort,
    });
    await server.start({ transportType: "httpStream", httpStream: { port: mcpPort, host: "127.0.0.1" } });
    mcpServer = server;
    mcpUrl = new URL(`http://127.0.0.1:${mcpPort}/mcp`);
  });

  after(async () => {
    await mcpServer?.stop();
    await new Promise<void>((r) => backend.close(() => r()));
  });

  async function withClient<T>(use: (client: Client) => Promise<T>): Promise<T> {
    const transport = new StreamableHTTPClientTransport(mcpUrl, {
      requestInit: { headers: { Authorization: "Bearer trinity_mcp_test" } },
    });
    const client = new Client({ name: "t", version: "1.0.0" });
    await client.connect(transport);
    try {
      return await use(client);
    } finally {
      await client.close();
    }
  }

  async function call(name: string, args: Record<string, unknown>): Promise<{ isError: boolean; text: string }> {
    return withClient(async (client) => {
      const result = (await client.callTool({ name, arguments: args })) as {
        isError?: boolean;
        content: Array<{ text: string }>;
      };
      return { isError: result.isError === true, text: result.content.map((c) => c.text).join("\n") };
    });
  }

  async function description(name: string): Promise<string> {
    return withClient(async (client) => {
      const { tools } = await client.listTools();
      const tool = tools.find((t) => t.name === name);
      assert.ok(tool, `${name} is listed to an agent's key`);
      return tool.description ?? "";
    });
  }

  for (const [tool, path] of [
    ["get_chat_history", "GET /api/agents/hermes/chat/history"],
    ["get_agent_logs", "GET /api/agents/hermes/logs?tail=100"],
  ] as const) {
    it(`${tool} returns the platform's refusal, with its code and sentence`, async () => {
      const out = await call(tool, { agent_name: "hermes" });
      assert.equal(out.isError, true, "a refusal is an error, never an empty answer");
      assert.match(out.text, /403/);
      assert.ok(out.text.includes(REFUSAL.code), out.text);
      assert.ok(out.text.includes(REFUSAL.message), out.text);
      assert.ok(seen.includes(path), "the read reached the backend, which refused it");
    });

    it(`${tool} still answers on an agent of the same owner`, async () => {
      const out = await call(tool, { agent_name: "iris" });
      assert.equal(out.isError, false);
      assert.ok(out.text.includes(SECRET));
    });
  }

  it("get_chat_history says where an agent's key may use it", async () => {
    const text = await description("get_chat_history");
    assert.ok(text.endsWith(HISTORY_SENTENCE), text);
  });

  it("get_agent_logs says where an agent's key may use it", async () => {
    const text = await description("get_agent_logs");
    assert.ok(text.endsWith(LOGS_SENTENCE), text);
  });
});
