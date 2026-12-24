/**
 * The proof that goes with a person's sign-in token (abilityai/trinity-enterprise#1752).
 *
 * The token is issued for the MCP address, so the backend accepts it only from
 * this server, which shows the internal secret. That secret opens more than a
 * sign-in does, so it goes out only beside such a token, only to the backend
 * this server was given, and never along a redirect.
 */
import { looksLikeSignInToken } from "./sign-in-token.js";

let backend = { url: "", secret: "" };

export function configureSignInProof(config: { apiUrl: string; secret: string }): void {
  backend = { url: config.apiUrl.replace(/\/+$/, ""), secret: config.secret };
}

/** `init`, with the proof added when its bearer is a sign-in token. */
export function withSignInProof(url: string | URL, init: RequestInit): RequestInit {
  if (!backend.secret || !backend.url || !String(url).startsWith(`${backend.url}/`)) return init;
  const headers = new Headers(init.headers);
  const bearer = headers.get("authorization");
  if (!bearer?.startsWith("Bearer ") || !looksLikeSignInToken(bearer.substring(7))) return init;
  headers.set("X-Internal-Secret", backend.secret);
  return { ...init, headers, redirect: "error" };
}
