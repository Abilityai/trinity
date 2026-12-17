/**
 * The text form of an MCP sign-in token, and of a sign-in grant where a run or a
 * session carries an MCP key id (abilityai/trinity-enterprise#1752).
 *
 * Twin of `src/backend/utils/sign_in_token.py`, which explains the format. Both
 * read `tests/fixtures/sign-in-tokens.json`. The grant id in a token names the
 * connection and proves nothing: the backend checks the secret on every request.
 */
export const SIGN_IN_TOKEN_PREFIX = "trinity_sit_";
export const SIGN_IN_GRANT_PREFIX = "signin:";

const TOKEN = /^trinity_sit_([ar])_([0-9a-f]{32})_([A-Za-z0-9_-]{43})$/;

export interface SignInToken {
  kind: "access" | "refresh";
  grantId: string;
}

/** Does this bearer belong to the sign-in branch, whole or damaged? */
export function looksLikeSignInToken(value: string | undefined): boolean {
  return typeof value === "string" && value.startsWith(SIGN_IN_TOKEN_PREFIX);
}

/** The kind and the grant a token names, or undefined when it is not a token. */
export function parseSignInToken(value: string | undefined): SignInToken | undefined {
  const match = typeof value === "string" ? TOKEN.exec(value) : null;
  if (!match) return undefined;
  return { kind: match[1] === "a" ? "access" : "refresh", grantId: match[2] };
}

/** Is this "key id" a sign-in grant, so not an MCP key's id? */
export function isSignInGrant(value: string | undefined): boolean {
  return typeof value === "string" && value.startsWith(SIGN_IN_GRANT_PREFIX);
}

/** What a person reads when the backend cannot check a credential. Not a refusal: the credential may be good. */
export const BACKEND_SILENT = "Trinity is not answering right now. Try again in a minute.";
