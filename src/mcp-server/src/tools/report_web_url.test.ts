/**
 * The `report` tool hands back the report's UI link (`web_url`).
 *
 * An agent that publishes a report and then links it from outside Trinity (a
 * chat card, an email) needs the link that opens THAT report. The backend
 * builds it under FRONTEND_URL and returns it on the create response; the tool
 * passes it through, and says null when the backend has none, rather than the
 * agent guessing a host or linking the home page.
 *
 * Runner: node:test → `node --import tsx --test src/tools/*.test.ts`.
 */
import { describe, it } from "node:test";
import { strict as assert } from "node:assert";

import { createReportTools } from "./reports.js";
import { TrinityClient } from "../client.js";
import type { McpAuthContext } from "../types.js";

const AGENT_CTX = {
  userId: "admin", userEmail: "a@example.com", keyName: "k",
  scope: "agent", agentName: "worker", mcpApiKey: "trinity_mcp_x",
} as McpAuthContext;

function toolsReturning(created: Record<string, unknown>) {
  const fake = {
    getBaseUrl: () => "http://backend",
    setToken: () => {},
    createReport: async () => created as never,
  } as unknown as TrinityClient;
  return createReportTools(fake, false);
}

const publish = async (tools: ReturnType<typeof toolsReturning>) =>
  JSON.parse(await tools.report.execute(
    { report_type: "ops.daily_health", title: "t", payload: { k: 1 } } as never,
    { session: AGENT_CTX },
  ));

const base = { id: "r-1", agent_name: "worker", report_type: "ops.daily_health", created_at: "2026-12-01T00:00:00Z" };

describe("report returns the report's web_url", () => {
  it("passes the backend's link through", async () => {
    const out = await publish(toolsReturning({
      ...base, web_url: "https://trinity.example.com/agents/worker?tab=reports&report=r-1",
    }));
    assert.equal(out.success, true);
    assert.equal(out.report_id, "r-1");
    assert.equal(out.web_url, "https://trinity.example.com/agents/worker?tab=reports&report=r-1");
  });

  it("is null when the backend has no link (FRONTEND_URL unset)", async () => {
    const out = await publish(toolsReturning({ ...base }));
    assert.equal(out.success, true);
    assert.equal(out.web_url, null);
  });
});
