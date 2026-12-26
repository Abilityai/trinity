/**
 * The `to` of a report or a message (trinity-enterprise#1853): one of the
 * tool's role words, or a canon role by id, `role:<id>`. The id's shape is the
 * backend's `ROLE_ID_RE`; the backend answers who the role reaches.
 */
import { z } from "zod";

const ROLE_ID_ADDRESS = /^role:[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

export function roleAddress<const W extends readonly [string, ...string[]]>(words: W) {
  return z.union([z.enum(words), z.string().regex(ROLE_ID_ADDRESS)]);
}

/** What the agent is told once a result started a run on the seat's holder. */
export const ROLE_RUN_NOTE =
  "An agent holds this seat, and the result was handed to it as a run. No reply comes back to you.";

/** Taught once per tool, in the same words. */
export const ROLE_ID_TEACHING =
  "`role:<id>` names a role from your organization's canon: the person seated in it receives this; " +
  "when no person is seated and an agent you may call holds the seat, it starts one run on that agent " +
  "(a paid run: at most 10 per role per hour, 50,000 characters). It is one way: no reply comes back, " +
  "unless a skill it names needs approval, and it asks for no decision. Use ask_operator for a decision.";
