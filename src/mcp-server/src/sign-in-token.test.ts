/**
 * The text form of an MCP sign-in token (abilityai/trinity-enterprise#1752).
 * Same answers as `src/backend/utils/sign_in_token.py`, from one shared file.
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import { isSignInGrant, looksLikeSignInToken, parseSignInToken } from "./sign-in-token.js";

const here = dirname(fileURLToPath(import.meta.url));
const vectors = JSON.parse(
  readFileSync(join(here, "../../../tests/fixtures/sign-in-tokens.json"), "utf-8")
) as {
  tokens: { why: string; token: string; kind: string | null; grant: string | null }[];
  looks_like: { why: string; token: string; yes: boolean }[];
  grant_refs: { why: string; value: string; yes: boolean }[];
};

for (const row of vectors.tokens) {
  test(`token: ${row.why}`, () => {
    const expected = row.kind === null ? undefined : { kind: row.kind, grantId: row.grant };
    assert.deepEqual(parseSignInToken(row.token), expected);
  });
}

for (const row of vectors.looks_like) {
  test(`prefix: ${row.why}`, () => assert.equal(looksLikeSignInToken(row.token), row.yes));
}

for (const row of vectors.grant_refs) {
  test(`grant: ${row.why}`, () => assert.equal(isSignInGrant(row.value), row.yes));
}

test("nothing is not a token or a grant", () => {
  assert.equal(parseSignInToken(undefined), undefined);
  assert.equal(looksLikeSignInToken(undefined), false);
  assert.equal(isSignInGrant(undefined), false);
});
