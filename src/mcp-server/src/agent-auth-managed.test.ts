// trinity-enterprise#1350: get_agent_auth words every mode the backend answers.
// `managed` used to come back with no description at all.
import { test } from "node:test";
import assert from "node:assert/strict";
import { createSubscriptionTools } from "./tools/subscriptions.js";
import type { TrinityClient } from "./client.js";

async function describe(mode: string) {
  const client = {
    getAgentAuth: async (name: string) => ({ agent_name: name, auth_mode: mode, has_api_key: false }),
  } as unknown as TrinityClient;
  const tools = createSubscriptionTools(client, false);
  return JSON.parse(await tools.getAgentAuth.execute({ agent_name: "atlas" }, undefined));
}

test("an agent on the included models is described as such", async () => {
  const answer = await describe("managed");
  assert.equal(answer.auth_mode, "managed");
  assert.equal(answer.description, "Using the models included with this instance");
});

test("an agent with no credential still says so", async () => {
  assert.equal((await describe("not_configured")).description, "No authentication configured");
});
