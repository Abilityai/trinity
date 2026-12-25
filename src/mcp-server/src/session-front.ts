/**
 * #4060 — keyed MCP sessions survive an MCP server restart.
 *
 * mcp-proxy (bundled by fastmcp) keeps transport sessions in a closure-private
 * map, mints ids with `randomUUID`, and answers any unknown `Mcp-Session-Id`
 * with `404 Session not found`. That is spec-correct, but a widely used client
 * never re-initializes on it, so every redeploy disconnected every operator and
 * agent until a manual `/mcp`. Neither library offers a hook for either half.
 *
 * This module wraps the listener mcp-proxy passes to `http.createServer` —
 * same process, same port, no fork — and owns the session id the client sees:
 *
 *  - A KEYED `initialize` (exactly server.ts's predicate: `Bearer <key>`) gets
 *    an outer id signed with HMAC over (random, issued-at, SHA-256 of the key).
 *    The inner random id never leaves the process.
 *  - A request on a known outer id must carry the key it is bound to, on every
 *    verb. Today mcp-proxy re-authenticates each request and SWAPS the
 *    session's auth to whatever key it carries, so a second valid key on a live
 *    session ran with the first key's tool surface; bound sessions close that.
 *  - An outer id this process does not hold (restart, or the session was
 *    reaped while idle) is REVIVED when its signature verifies for the key
 *    presented: a synthetic `initialize` + `notifications/initialized` on
 *    loopback with that key builds a fresh inner session — through the normal
 *    `authenticate`, so a revoked key fails exactly as on a fresh session — and
 *    the original request is forwarded on it. The client never notices.
 *  - KEYLESS sessions (#848/#2035 anonymous sign-in, where the id is
 *    bearer-equivalent) are never signed and never revived: their ids pass
 *    through untouched and keep the strict 404.
 *
 *  - A person's sign-in (trinity-enterprise#1752) is bound by its GRANT, which
 *    the token names in its readable part: the token is replaced every hour and
 *    the session goes on. The secret part is checked behind this module, on
 *    every request. The 401 of an outside caller carries the pointer to the
 *    sign-in page from here, because this is the one place every 401 passes:
 *    the library's own, `authenticate`'s, and the one a revival relays.
 *
 * Fail-closed: no secret, or the listener cannot be captured (a library
 * upgrade moved `http.createServer`), means a warning and today's behaviour.
 * `session-front.guard.test.ts` fails the build when the capture point moves.
 */
import http, { type IncomingMessage, type ServerResponse } from "node:http";
import {
  createHash,
  createHmac,
  hkdfSync,
  randomBytes,
  timingSafeEqual,
} from "node:crypto";
import { classifyPeer, edgeHeader, REASON_UNREACHABLE, refusalFor, type ExternalAccessSource, type PeerClass, type SignInSource, type Verdict } from "./external-access.js";
import { BACKEND_SILENT, parseSignInToken } from "./sign-in-token.js";

type Listener = (req: IncomingMessage, res: ServerResponse) => void;

const HEADER = "mcp-session-id";
/** ent#1101 — set by `front()` on every forwarded request; an incoming copy is stripped. No consumer yet. */
export const PEER_CLASS_HEADER = "x-trinity-peer-class";
/** Inside addresses named in the Cloudflare-header warning after a start; later ones are refused or served without a line. */
const MAX_EDGE_WARNINGS = 8;
/**
 * ent#1101 — the ONLY off-box requests that pass while the switch is off (or
 * unverified): the fastmcp health path (default `/health`, no `basePath` set
 * in server.ts) that the Dockerfile `HEALTHCHECK`, the prod/hosted compose
 * healthchecks and `scripts/deploy/verify-platform.sh` dial — GET and HEAD
 * only, since `wget --spider` sends HEAD — and `DELETE` on the stream
 * endpoint, so a client can clean its session up after a toggle-off (T4).
 */
export const HEALTH_PATH = "/health";
const STREAM_PATH = "/mcp";
/** The paths that open a session: the stream, and the legacy SSE transport. */
const SESSION_PATHS: ReadonlySet<string> = new Set([STREAM_PATH, "/sse"]);
const ID_PREFIX = "t1";
const RAND_BYTES = 16;
const TAG_BYTES = 16;
const HKDF_INFO = "trinity-mcp-session-revival-v1";

/** A signed id may be revived this long after it was issued. */
export const REVIVE_MAX_AGE_MS = 30 * 24 * 60 * 60 * 1000;
/** Tolerated clock skew for an issued-at in the future. */
const FUTURE_SKEW_MS = 60 * 1000;
/** Outer→inner mappings held; insertion-ordered, oldest evicted first. */
export const MAX_MAPPED_SESSIONS = 10_000;
/** Explicitly DELETEd ids, refused for revival within this process. */
const MAX_TOMBSTONES = 10_000;
/** Revivals in flight at once (a restart storm queues, it is not refused). */
export const MAX_CONCURRENT_REVIVALS = 32;
/** Revivals queued or in flight per key. */
export const MAX_REVIVALS_PER_KEY = 16;
/** Never synthesise this version: it routes to the stateless modern leg. */
const STATELESS_PROTOCOL = "2026-07-28";
const DEFAULT_PROTOCOL = "2025-03-26";

/**
 * The API key in an Authorization header, by EXACTLY the rule server.ts's
 * `authenticate` applies (`startsWith("Bearer ")`, `substring(7)`). Anything
 * else is the anonymous tier and must never be signed.
 */
export function bearerKey(header: string | string[] | undefined): string | undefined {
  const h = Array.isArray(header) ? header[0] : header;
  if (!h || !h.startsWith("Bearer ")) return undefined;
  return h.substring(7);
}

/** What a session is bound to: the key, or the grant of a sign-in token. A header cannot hold the NUL. */
const keyFingerprint = (key: string): Buffer => {
  const token = parseSignInToken(key);
  return createHash("sha256").update(token?.kind === "access" ? `grant\0${token.grantId}` : key).digest();
};

/** Strict base64url: the decoded bytes must re-encode to the exact input. */
function decodeExact(part: string, bytes: number): Buffer | undefined {
  if (!/^[A-Za-z0-9_-]+$/.test(part)) return undefined;
  const buf = Buffer.from(part, "base64url");
  if (buf.length !== bytes || buf.toString("base64url") !== part) return undefined;
  return buf;
}

export interface SessionIdCodec {
  issue(key: string, nowMs: number): string;
  /** The issued-at (ms) when `id` is a genuine id issued to `key`, else undefined. */
  verify(id: string, key: string): number | undefined;
}

export function createSessionIdCodec(secret: string): SessionIdCodec {
  const macKey = Buffer.from(hkdfSync("sha256", secret, Buffer.alloc(0), HKDF_INFO, 32));
  const tag = (rand: Buffer, issued: Buffer, fp: Buffer) =>
    createHmac("sha256", macKey)
      .update(ID_PREFIX)
      .update(rand)
      .update(issued)
      .update(fp)
      .digest()
      .subarray(0, TAG_BYTES);
  return {
    issue(key, nowMs) {
      const rand = randomBytes(RAND_BYTES);
      const issued = Buffer.alloc(4);
      issued.writeUInt32BE(Math.floor(nowMs / 1000));
      const t = tag(rand, issued, keyFingerprint(key));
      return [ID_PREFIX, rand.toString("base64url"), issued.toString("base64url"), t.toString("base64url")].join(".");
    },
    verify(id, key) {
      const parts = id.split(".");
      if (parts.length !== 4 || parts[0] !== ID_PREFIX) return undefined;
      const rand = decodeExact(parts[1], RAND_BYTES);
      const issued = decodeExact(parts[2], 4);
      const given = decodeExact(parts[3], TAG_BYTES);
      if (!rand || !issued || !given) return undefined;
      const expected = tag(rand, issued, keyFingerprint(key));
      if (!timingSafeEqual(given, expected)) return undefined;
      return issued.readUInt32BE() * 1000;
    },
  };
}

/**
 * The path mcp-proxy routes on — `new URL(req.url, "http://localhost")
 * .pathname`, the exact parse at `startHTTPServer` — which resolves dot
 * segments (`/x/../mcp`), percent-encoded dots (`/%2e/mcp`) and absolute-form
 * targets (`http://h/mcp`) to `/mcp`. A raw-string match on `req.url` saw none
 * of those. Undefined when the target does not parse at all.
 */
export function parsedPath(url: string | undefined): string | undefined {
  try {
    return new URL(url ?? "", "http://localhost").pathname;
  } catch {
    return undefined;
  }
}

/**
 * ent#1101 — may an off-box request pass WITHOUT a verdict? An allowlist on
 * the parsed path, so `/sse` + `/messages` (the legacy SSE transport mcp-proxy
 * serves by default and fastmcp cannot turn off), `/ping`, `/mcpx`, every
 * spelling of `/mcp`, and any transport a future library bump adds are closed
 * by construction, not by enumeration. An unparsable target is refused.
 */
export function offBoxAlwaysOpen(method: string | undefined, url: string | undefined): boolean {
  const path = parsedPath(url);
  if (path === undefined) return false;
  if (path === HEALTH_PATH) return method === "GET" || method === "HEAD";
  if (path === STREAM_PATH) return method === "DELETE";
  return false;
}

/** First 8 characters of the random part — the only form an outer id is logged in. */
export const idPrefix = (id: string): string => (id.split(".")[1] ?? id).slice(0, 8);

/**
 * Synthetic revival `initialize` requests, as seen by `authenticate`, mapped to
 * the outer id's log prefix. server.ts audits a revival when it authenticates a
 * request found here, so the row carries the key identity it already resolved.
 */
export const revivalRequests = new WeakMap<IncomingMessage, string>();

function setRequestHeader(req: IncomingMessage, name: string, value: string | undefined): void {
  const raw = req.rawHeaders;
  const out: string[] = [];
  for (let i = 0; i < raw.length; i += 2) {
    if (raw[i].toLowerCase() !== name) out.push(raw[i], raw[i + 1]);
  }
  if (value !== undefined) out.push(name, value);
  // The bundled transport reads rawHeaders (hono adapter); mcp-proxy reads headers.
  req.rawHeaders = out;
  const headers = { ...req.headers };
  delete headers[name];
  if (value !== undefined) headers[name] = value;
  req.headers = headers;
}

function headerCount(req: IncomingMessage, name: string): number {
  let n = 0;
  for (let i = 0; i < req.rawHeaders.length; i += 2) if (req.rawHeaders[i].toLowerCase() === name) n++;
  return n;
}

const sessionNotFound = (res: ServerResponse) => {
  res.setHeader("Content-Type", "application/json");
  res.writeHead(404).end(JSON.stringify({ jsonrpc: "2.0", error: { code: -32001, message: "Session not found" }, id: null }));
};

interface Mapping {
  inner: string;
  fp: Buffer;
}

interface SyntheticResult {
  status: number;
  headers: http.IncomingHttpHeaders;
  body: string;
}

export interface SessionFrontOptions {
  secret: string;
  host: string;
  port: number;
  now?: () => number;
  maxMapped?: number;
  /** ent#1101 — the external-access verdict source; every off-box request outside `offBoxAlwaysOpen` is refused unless it says on. */
  externalAccess: ExternalAccessSource;
  /** ent#1101 — the peer rule (default: `classifyPeer` over the socket address); injected by tests. */
  classifyPeer?: (req: IncomingMessage) => PeerClass;
  /** trinity-enterprise#1752 — where a person signs in; absent when this server asks for no credential at all. */
  signIn?: SignInSource;
}

export interface SessionFront {
  /** True when the listener was captured and a secret is set. */
  readonly active: boolean;
  /** FastMCP `disconnect`: the inner session is gone; its outer id revives on next use. */
  innerClosed(innerId: string | undefined): void;
  /** Outer ids currently mapped (tests). */
  readonly mappedCount: number;
}

/**
 * Run `start` (which must call `http.createServer` exactly once, as fastmcp's
 * httpStream start does through mcp-proxy) with the session front installed.
 */
export async function startWithSessionFront(
  start: () => Promise<void>,
  opts: SessionFrontOptions
): Promise<SessionFront> {
  const now = opts.now ?? Date.now;
  const maxMapped = opts.maxMapped ?? MAX_MAPPED_SESSIONS;
  const codec = opts.secret ? createSessionIdCodec(opts.secret) : undefined;
  const nonce = randomBytes(32).toString("hex");
  const nonceBuf = Buffer.from(nonce);
  const synthHost = ["", "0.0.0.0", "::", "[::]"].includes(opts.host) ? "127.0.0.1" : opts.host;

  const byOuter = new Map<string, Mapping>();
  const byInner = new Map<string, string>();
  const tombstones = new Set<string>();
  const inFlight = new Map<string, Promise<SyntheticResult | string>>();
  const perKey = new Map<string, number>();
  let running = 0;
  const waiters: Array<() => void> = [];

  const classify = opts.classifyPeer ?? ((req: IncomingMessage) => classifyPeer(req.socket?.remoteAddress));
  let warnedBridgePeer = false;
  // One line per distinct inside address, so one caller cannot use up the line
  // of a tunnel route that is set up wrong. Bounded, so it cannot flood the log.
  const warnedEdgeAddrs = new Set<string>();

  // ent#1101: the listener is captured UNCONDITIONALLY — the external-access
  // gate must front every request whether or not a secret enables revival —
  // and a capture that fails refuses to start rather than serve an ungated
  // listener (a fastmcp bump that moves `http.createServer` fails here, loudly).
  let inner: Listener | undefined;
  const original = http.createServer;
  (http as any).createServer = (...args: unknown[]) => {
    (http as any).createServer = original;
    const listener = args.find((a) => typeof a === "function") as Listener | undefined;
    if (!listener) return (original as any).apply(http, args);
    inner = listener;
    const rest = args.filter((a) => a !== listener);
    const server = (original as any).call(http, ...rest, front);
    // Past node's default count of 1,000 header lines the answer depends on
    // the version: 22.23.0 and 24.16.0 drop the extra lines and serve the
    // request, which would hide a Cloudflare header from the rule in `front`;
    // 22.24 and 24.19 answer 431. With no count limit the rule depends on
    // neither. Node's header SIZE limit (16 KiB) still answers 431.
    server.maxHeadersCount = 0;
    return server;
  };
  try {
    await start();
  } finally {
    (http as any).createServer = original;
  }
  if (!inner) {
    throw new Error("[ent#1101] could not wrap the MCP HTTP listener: refusing to serve /mcp without the external-access gate");
  }

  if (!codec) {
    console.warn("[#4060] INTERNAL_API_SECRET unset: MCP sessions will not survive a restart");
  }
  const active = Boolean(codec && inner);

  function remember(outer: string, innerId: string, fp: Buffer): void {
    const old = byOuter.get(outer);
    if (old) byInner.delete(old.inner);
    byOuter.delete(outer);
    byOuter.set(outer, { inner: innerId, fp });
    byInner.set(innerId, outer);
    while (byOuter.size > maxMapped) {
      const [oldest, m] = byOuter.entries().next().value as [string, Mapping];
      byOuter.delete(oldest);
      byInner.delete(m.inner);
    }
  }

  function forget(outer: string): void {
    const m = byOuter.get(outer);
    if (!m) return;
    byOuter.delete(outer);
    byInner.delete(m.inner);
  }

  function tombstone(outer: string): void {
    tombstones.add(outer);
    if (tombstones.size > MAX_TOMBSTONES) tombstones.delete(tombstones.values().next().value as string);
  }

  async function slot<T>(fn: () => Promise<T>): Promise<T> {
    if (running >= MAX_CONCURRENT_REVIVALS) await new Promise<void>((r) => waiters.push(r));
    running++;
    try {
      return await fn();
    } finally {
      running--;
      waiters.shift()?.();
    }
  }

  function synthetic(authorization: string, body: unknown, sessionId?: string, protocol?: string, outerPrefix?: string): Promise<SyntheticResult> {
    return new Promise((resolve, reject) => {
      const headers: Record<string, string> = {
        "content-type": "application/json",
        accept: "application/json, text/event-stream",
        authorization,
        "x-trinity-session-front": nonce,
      };
      if (sessionId) headers[HEADER] = sessionId;
      if (protocol) headers["mcp-protocol-version"] = protocol;
      if (outerPrefix) headers["x-trinity-revival-of"] = outerPrefix;
      const req = http.request(
        { host: synthHost, port: opts.port, path: "/mcp", method: "POST", headers, agent: false },
        (res) => {
          let data = "";
          res.setEncoding("utf8");
          res.on("data", (c) => (data += c));
          res.on("end", () => resolve({ status: res.statusCode ?? 0, headers: res.headers, body: data }));
        }
      );
      req.on("error", reject);
      req.end(JSON.stringify(body));
    });
  }

  /** A fresh inner session for `outer`, or the failed initialize to relay. */
  function revive(outer: string, authorization: string, fp: Buffer, protocol: string): Promise<SyntheticResult | string> {
    const pending = inFlight.get(outer);
    if (pending) return pending;
    const fpKey = fp.toString("hex");
    if ((perKey.get(fpKey) ?? 0) >= MAX_REVIVALS_PER_KEY) {
      return Promise.resolve({ status: 503, headers: { "retry-after": "1" }, body: "" });
    }
    perKey.set(fpKey, (perKey.get(fpKey) ?? 0) + 1);
    const p = slot(async () => {
      const init = await synthetic(
        authorization,
        {
          jsonrpc: "2.0",
          id: "trinity-session-revival",
          method: "initialize",
          params: { protocolVersion: protocol, capabilities: {}, clientInfo: { name: "trinity-session-revival", version: "1" } },
        },
        undefined,
        protocol,
        idPrefix(outer)
      );
      const innerId = init.headers[HEADER];
      if (init.status !== 200 || typeof innerId !== "string") return init;
      await synthetic(authorization, { jsonrpc: "2.0", method: "notifications/initialized" }, innerId, protocol);
      remember(outer, innerId, fp);
      console.log(`[#4060] revived MCP session ${idPrefix(outer)}…`);
      return innerId;
    }).finally(() => {
      inFlight.delete(outer);
      const left = (perKey.get(fpKey) ?? 1) - 1;
      if (left > 0) perKey.set(fpKey, left);
      else perKey.delete(fpKey);
    });
    inFlight.set(outer, p);
    return p;
  }

  /** Rewrite the inner id on the way out; mint the outer id for a keyed initialize. */
  function patchResponse(res: ServerResponse, outer: string | undefined, key: string | undefined, fp: Buffer | undefined, method: string | undefined): void {
    const writeHead = res.writeHead;
    (res as any).writeHead = function (status: number, ...rest: any[]) {
      const headerObj = rest.find((o) => o && typeof o === "object" && !Array.isArray(o));
      const fromObj = headerObj ? Object.keys(headerObj).find((k) => k.toLowerCase() === HEADER) : undefined;
      const innerId = (res.getHeader(HEADER) as string | undefined) ?? (fromObj ? headerObj[fromObj] : undefined);
      let replacement: string | undefined;
      if (typeof innerId === "string") {
        replacement = byInner.get(innerId);
        if (!replacement && key && fp && !outer && status >= 200 && status < 300) {
          replacement = codec!.issue(key, now());
          remember(replacement, innerId, fp);
        }
      }
      if (typeof innerId === "string" && (replacement || key)) {
        // Keyed traffic never sees an inner id; an unmapped one is stripped.
        if (res.getHeader(HEADER) !== undefined) {
          if (replacement) res.setHeader(HEADER, replacement);
          else res.removeHeader(HEADER);
        }
        if (fromObj) {
          if (replacement) headerObj[fromObj] = replacement;
          else delete headerObj[fromObj];
        }
      }
      if (outer && status === 404) forget(outer); // inner reaped in a race: revive next time
      if (outer && method === "DELETE" && status >= 200 && status < 300) {
        forget(outer);
        tombstone(outer);
      }
      return (writeHead as any).call(this, status, ...rest);
    };
  }

  function front(req: IncomingMessage, res: ServerResponse): void {
    const marker = req.headers["x-trinity-session-front"];
    if (typeof marker === "string" && marker.length === nonce.length && timingSafeEqual(Buffer.from(marker), nonceBuf)) {
      const revivalOf = req.headers["x-trinity-revival-of"];
      setRequestHeader(req, "x-trinity-session-front", undefined);
      setRequestHeader(req, "x-trinity-revival-of", undefined);
      if (typeof revivalOf === "string") revivalRequests.set(req, revivalOf);
      return inner!(req, res);
    }
    // A forged marker is just another header to strip.
    setRequestHeader(req, "x-trinity-session-front", undefined);
    setRequestHeader(req, "x-trinity-revival-of", undefined);

    // ent#1101: the external-access gate — before authenticate, before the
    // session layer. The peer class is stamped on every forwarded request.
    // Off-box, the decision is an ALLOWLIST on the parsed path: only the
    // health probe and a session DELETE pass without an "on" verdict.
    //
    // The socket address is not the whole answer: a tunnel route that reaches
    // this server under a name other than the pinned ones arrives from the
    // agent network. A request that carries one of Cloudflare's request
    // headers came from outside whatever its address, so an on-box peer with
    // one is off-box. It can only restrict, and it sits here, after the peer
    // rule, so an injected rule gets it too.
    let peer = classify(req);
    const edge = peer === "on-box" ? edgeHeader(req.headers) : undefined;
    if (edge) {
      peer = "off-box";
      const addr = req.socket?.remoteAddress ?? "unknown";
      if (warnedEdgeAddrs.size < MAX_EDGE_WARNINGS && !warnedEdgeAddrs.has(addr)) {
        warnedEdgeAddrs.add(addr);
        console.warn(`[external-access] a request from an inside address (${addr}) carries the Cloudflare header ${edge}: it is treated as an outside caller, so External MCP access applies to it. A tunnel route that reaches the MCP server over the agent network looks like this; the bundled tunnel reaches it through the frontend or as http://trinity-mcp-server:8080. Logged once per address, for the first ${MAX_EDGE_WARNINGS} addresses after a start.`);
      }
    }
    setRequestHeader(req, PEER_CLASS_HEADER, peer);
    if (peer === "off-box" && !offBoxAlwaysOpen(req.method, req.url)) {
      const fresh = opts.externalAccess.cached();
      if (fresh) {
        if (fresh.kind !== "on") return refuse(req, res, fresh, edge !== undefined);
        return outside(req, res);
      }
      req.pause();
      opts.externalAccess.verdict().then(
        (verdict) => {
          if (verdict.kind !== "on") return refuse(req, res, verdict, edge !== undefined);
          req.resume();
          outside(req, res);
        },
        (error) => {
          console.error("[ent#1101] external-access verdict failed:", error);
          refuse(req, res, { kind: "unverified", reason: REASON_UNREACHABLE }, edge !== undefined);
        }
      );
      return;
    }
    if (peer === "off-box") return outside(req, res);
    afterGate(req, res);
  }

  /**
   * An outside caller past the gate: every 401 points at the sign-in of the
   * address it came in on, and where there is one a caller with no credential
   * gets that answer here, before the keyless tier (#848) would open a session
   * that never learns about it. The agent network is never pointed anywhere.
   */
  function outside(req: IncomingMessage, res: ServerResponse): void {
    const pointer = opts.signIn?.signInAt(req.headers.host);
    if (!pointer) return afterGate(req, res);
    const keyless = bearerKey(req.headers.authorization) === undefined;
    if (pointer !== "unknown") pointOn401(res, `Bearer ${keyless ? "" : 'error="invalid_token", '}resource_metadata="${pointer}"`);
    const opensSession = SESSION_PATHS.has(parsedPath(req.url) ?? "") && (req.method === "POST" || req.method === "GET");
    if (!keyless || !opensSession) return afterGate(req, res);
    req.resume();
    req.on("data", () => {});
    const [status, message] = pointer === "unknown" ? [503, BACKEND_SILENT] : [401, "Missing or invalid Authorization header"];
    if (status === 503) res.setHeader("Retry-After", "5");
    res.setHeader("Content-Type", "application/json");
    res.writeHead(status as number).end(JSON.stringify({ jsonrpc: "2.0", error: { code: -32000, message }, id: null }));
  }

  function pointOn401(res: ServerResponse, challenge: string): void {
    const writeHead = res.writeHead;
    (res as any).writeHead = function (status: number, ...rest: any[]) {
      if (status === 401) {
        for (const o of rest) {
          if (!o || typeof o !== "object" || Array.isArray(o)) continue;
          for (const k of Object.keys(o)) if (k.toLowerCase() === "www-authenticate") delete o[k];
        }
        res.setHeader("WWW-Authenticate", challenge);
      }
      return (writeHead as any).call(this, status, ...rest);
    };
  }

  /** `byHeader`: the peer was on-box by its address and off-box by a Cloudflare header, so it is no bridge gateway. */
  function refuse(req: IncomingMessage, res: ServerResponse, verdict: Verdict, byHeader: boolean): void {
    const refusal = refusalFor(verdict)!;
    const addr = req.socket?.remoteAddress ?? "";
    if (!byHeader && !warnedBridgePeer && /^(::ffff:)?172\./.test(addr)) {
      warnedBridgePeer = true;
      console.warn(`[ent#1101] refused an off-box MCP peer at ${addr} that looks like a Docker bridge address (a host-forwarded raw-port caller, or an IPv6-enabled daemon); agents on trinity-agent-network are never refused. First occurrence only.`);
    }
    req.resume();
    req.on("data", () => {});
    res.writeHead(refusal.status, refusal.headers).end(refusal.body);
  }

  function afterGate(req: IncomingMessage, res: ServerResponse): void {
    // No secret → no signed ids and no revival: today's behaviour past the gate.
    if (!codec) return inner!(req, res);
    const count = headerCount(req, HEADER);
    if (count > 1) {
      res.setHeader("Content-Type", "application/json");
      res.writeHead(400).end(JSON.stringify({ jsonrpc: "2.0", error: { code: -32000, message: "Bad Request: multiple Mcp-Session-Id headers" }, id: null }));
      return;
    }
    const sessionId = count === 1 ? (req.headers[HEADER] as string) : undefined;
    const authorization = req.headers.authorization as string | undefined;
    const key = bearerKey(authorization);
    const fp = key !== undefined ? keyFingerprint(key) : undefined;

    if (!sessionId) {
      patchResponse(res, undefined, key, fp, req.method);
      return inner!(req, res);
    }

    const mapped = byOuter.get(sessionId);
    if (mapped) {
      if (!fp || !timingSafeEqual(fp, mapped.fp)) return sessionNotFound(res);
      byOuter.delete(sessionId); // refresh recency
      byOuter.set(sessionId, mapped);
      setRequestHeader(req, HEADER, mapped.inner);
      patchResponse(res, sessionId, key, fp, req.method);
      return inner!(req, res);
    }

    if (key === undefined) {
      // Keyless: a raw (anonymous) id passes through untouched, but never an
      // inner id that belongs to a keyed session.
      if (byInner.has(sessionId)) return sessionNotFound(res);
      return inner!(req, res);
    }

    // Keyed, unknown to this process: revive when the id is genuinely ours and this key's.
    if (byInner.has(sessionId)) return sessionNotFound(res); // an inner id is never presented directly
    const issuedAt = codec!.verify(sessionId, key);
    const t = now();
    if (issuedAt === undefined || tombstones.has(sessionId) || t - issuedAt > REVIVE_MAX_AGE_MS || issuedAt - t > FUTURE_SKEW_MS) {
      return inner!(req, res); // not ours: mcp-proxy answers 404 as it always has
    }
    const requested = req.headers["mcp-protocol-version"];
    const protocol = typeof requested === "string" && requested && requested !== STATELESS_PROTOCOL ? requested : DEFAULT_PROTOCOL;

    req.pause();
    revive(sessionId, authorization!, fp!, protocol).then(
      (result) => {
        if (typeof result === "string") {
          setRequestHeader(req, HEADER, result);
          patchResponse(res, sessionId, key, fp, req.method);
          req.resume();
          return inner!(req, res);
        }
        // The revival initialize was refused (revoked key, backend down, cap):
        // relay it as a fresh session's initialize would have been answered.
        req.resume();
        req.on("data", () => {});
        const headers: Record<string, string> = {};
        for (const [k, v] of Object.entries(result.headers)) {
          if (typeof v === "string" && ["content-type", "www-authenticate", "retry-after"].includes(k)) headers[k] = v;
        }
        if (result.status === 200) return sessionNotFound(res);
        res.writeHead(result.status, headers).end(result.body);
      },
      (error) => {
        console.error(`[#4060] revival of ${idPrefix(sessionId)}… failed:`, error);
        req.resume();
        sessionNotFound(res);
      }
    );
  }

  return {
    active,
    innerClosed(innerId) {
      if (!innerId) return;
      const outer = byInner.get(innerId);
      if (outer) forget(outer);
    },
    get mappedCount() {
      return byOuter.size;
    },
  };
}
