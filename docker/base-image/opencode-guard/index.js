// The Trinity guard plugin for OpenCode (trinity-enterprise#1382).
//
// OpenCode has no Claude-style hooks; it loads plugins. This one runs the same
// root-owned Python guardrail hooks Claude Code runs, through
// /opt/trinity/hooks/opencode-bridge.py, which holds every mapping and every
// decision. This file only spawns the bridge, pipes JSON to it, and throws or
// replaces what the bridge says.
//
// Shape fixed by the pinned loader (1.18.32): an ES module whose named export
// is an async function, importing node built-ins only. A CommonJS export is
// logged as "Plugin export is not a function" and the turn runs on without it.
//
// Liveness: Trinity starts every OpenCode turn's agent (a fresh `trinity-…`
// primary agent, named to this plugin in TRINITY_TURN_AGENT) with the rule
// `"*": "deny"` first in its permission. An agent's rules are evaluated after
// every config `permission` and `tools` rule and the last match wins, so no
// config layer, the agent's own workspace files included, can offer the model
// a tool past it. The config hook below lifts that one rule from that one agent,
// and only when the bridge's files are intact; it leaves the agent's other
// denies and every config `permission`, an owner's own `"*": "deny"` included.
// A turn whose plugin did not load, failed to load, found its bridge broken or
// did not find the turn agent keeps the gate. The marker file it writes is how
// the agent server tells, after the turn, whether the guard ran.
import fs from "fs";
import path from "path";
import { spawn } from "child_process";

const ENV = "/usr/bin/env";
const PYTHON = "/usr/local/bin/python3";
const HOME = "/home/developer";
const BRIDGE = "/opt/trinity/hooks/opencode-bridge.py";
const ROOT_UID = 0;
// Must equal opencode_runtime.GUARD_FILES (unit-tested).
const GUARD_FILES = [
  "/opt/trinity/opencode-guard",
  "/opt/trinity/opencode-guard/index.js",
  "/opt/trinity/hooks/opencode-bridge.py",
  "/opt/trinity/hooks/lib.py",
  "/opt/trinity/hooks/bash-guardrail.py",
  "/opt/trinity/hooks/file-guardrail.py",
  "/opt/trinity/hooks/output-scanner.py",
  "/opt/trinity/hooks/skill-gate.py",
  "/opt/trinity/hooks/_skill_gate.py",
];
const MARKER_NAME = "trinity-guard-loaded";
const NONCE_ENV = "TRINITY_GUARD_NONCE";
// Must equal opencode_runtime.GUARD_TURN_AGENT_ENV and TURN_AGENT_PREFIX (unit-tested).
const TURN_AGENT_ENV = "TRINITY_TURN_AGENT";
const TURN_AGENT_PREFIX = "trinity-";
// Trinity's own deadline per bridge run: never left to OpenCode to time out.
const DEADLINE_MS = 30000;
const OUTPUT_MAX_BYTES = 64 * 1024 * 1024;
const INTERNAL_ERROR = "Guardrail: internal error (fail-closed)";
const BLOCKED = "Guardrail blocked by Trinity.";
// output-scanner.py WITHHELD_ERROR_OTHER (unit-tested).
const WITHHELD =
  "[Output withheld: Trinity's credential check failed. Do not try to get this output another way.]";

function bridgeIntact() {
  try {
    for (const file of GUARD_FILES) {
      const st = fs.statSync(file);
      if (st.uid !== ROOT_UID) return false;
      try {
        fs.accessSync(file, fs.constants.W_OK);
        return false;
      } catch {
        // not writable by this process: as it must be
      }
    }
    return true;
  } catch {
    return false;
  }
}

// The turn agent's permission object, when it is there and still carries the
// gate; otherwise null, and the gate stays.
function turnAgentGate(cfg, name) {
  if (typeof name !== "string" || !name.startsWith(TURN_AGENT_PREFIX)) return null;
  const agents = cfg && cfg.agent && typeof cfg.agent === "object" ? cfg.agent : null;
  if (!agents || !Object.prototype.hasOwnProperty.call(agents, name)) return null;
  const agent = agents[name];
  const permission = agent && typeof agent === "object" ? agent.permission : null;
  if (!permission || typeof permission !== "object" || permission["*"] !== "deny") return null;
  return permission;
}

function runBridge(mode, payload) {
  return new Promise((resolve) => {
    let child;
    let settled = false;
    const out = [];
    const err = [];
    let size = 0;
    const finish = (code) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve({
        code,
        stdout: Buffer.concat(out).toString("utf8"),
        stderr: Buffer.concat(err).toString("utf8"),
      });
    };
    const timer = setTimeout(() => {
      try {
        child.kill("SIGKILL");
      } catch {
        // already gone
      }
      finish(-2);
    }, DEADLINE_MS);
    try {
      child = spawn(ENV, ["-i", `HOME=${HOME}`, PYTHON, "-I", "-S", BRIDGE, mode], {
        stdio: ["pipe", "pipe", "pipe"],
      });
    } catch {
      finish(-1);
      return;
    }
    const collect = (sink) => (chunk) => {
      size += chunk.length;
      if (size > OUTPUT_MAX_BYTES) {
        try {
          child.kill("SIGKILL");
        } catch {
          // already gone
        }
        finish(-3);
        return;
      }
      sink.push(chunk);
    };
    child.stdout.on("data", collect(out));
    child.stderr.on("data", collect(err));
    child.on("error", () => finish(-1));
    child.on("close", (code) => finish(typeof code === "number" ? code : -1));
    child.stdin.on("error", () => {});
    try {
      child.stdin.end(JSON.stringify(payload));
    } catch {
      finish(-1);
    }
  });
}

// The scanner's answer turned into what OpenCode hands the model, or null.
async function mapOut(tool, mode, scanner, context, content) {
  const payload = { tool, mode, scanner, context };
  if (content !== undefined) payload.content = content;
  const r = await runBridge("map-out", payload);
  if (r.code !== 0) return null;
  try {
    const parsed = JSON.parse(r.stdout);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}

export const TrinityGuard = async (input) => {
  const context = {
    directory: input && typeof input.directory === "string" ? input.directory : null,
    worktree: input && typeof input.worktree === "string" ? input.worktree : null,
    config_home: process.env.XDG_CONFIG_HOME || null,
    config_dir: process.env.OPENCODE_CONFIG_DIR || null,
    mcp_servers: [],
    skill_paths: [],
    skill_urls: [],
  };
  const nonce = process.env[NONCE_ENV] || "";
  const turnAgent = process.env[TURN_AGENT_ENV] || "";
  // A tool's own child processes do not need them.
  delete process.env[NONCE_ENV];
  delete process.env[TURN_AGENT_ENV];
  // callID -> { from, to }: a failed call's error text, scanned once.
  const scannedErrors = new Map();

  const writeMarker = (state) => {
    // No nonce: an opencode a tool started inside a turn. Its marker would
    // replace the turn's own, and the turn would read as not loaded.
    if (!context.config_home || !nonce) return;
    try {
      fs.writeFileSync(
        path.join(context.config_home, MARKER_NAME),
        JSON.stringify({ nonce, state }),
        { mode: 0o600 },
      );
    } catch {
      // the agent server reads a missing marker as "not loaded"
    }
  };

  const scanFailure = async (tool, error) => {
    const r = await runBridge("failure", { tool, error, context });
    if (r.code !== 0) return WITHHELD;
    if (r.stdout.trim() === "") return error;
    const mapped = await mapOut(tool, "failure", r.stdout, context);
    return mapped && typeof mapped.output === "string" ? mapped.output : WITHHELD;
  };

  return {
    config: async (cfg) => {
      const mcp = cfg && cfg.mcp && typeof cfg.mcp === "object" ? cfg.mcp : {};
      context.mcp_servers = Object.keys(mcp);
      const skills = cfg && cfg.skills && typeof cfg.skills === "object" ? cfg.skills : {};
      context.skill_paths = Array.isArray(skills.paths) ? skills.paths.filter((p) => typeof p === "string") : [];
      context.skill_urls = Array.isArray(skills.urls) ? skills.urls.filter((p) => typeof p === "string") : [];
      if (!bridgeIntact()) return writeMarker("bridge_missing");
      const gate = turnAgentGate(cfg, turnAgent);
      if (!gate) return writeMarker("turn_agent_missing");
      delete gate["*"];
      writeMarker("loaded");
    },

    "tool.execute.before": async (input, output) => {
      const args = output && output.args && typeof output.args === "object" ? output.args : {};
      const r = await runBridge("before", { tool: input && input.tool, args, context });
      if (r.code === 0 && r.stdout.trim() === "") return;
      if (r.code === 2) throw new Error((r.stderr.trim() || BLOCKED).slice(0, 4000));
      throw new Error(INTERNAL_ERROR);
    },

    "tool.execute.after": async (input, output) => {
      if (!output || typeof output !== "object") return;
      const tool = input && input.tool;
      // An MCP result: its whole content array, every item of every type.
      const content =
        typeof output.output !== "string" && Array.isArray(output.content) ? output.content : null;
      const payload = { tool, args: input && input.args, context };
      if (content) payload.content = content;
      else payload.output = typeof output.output === "string" ? output.output : null;
      const r = await runBridge("after", payload);
      // In place: OpenCode reads the same array after this hook returns.
      const replace = (items) => content.splice(0, content.length, ...items);
      const withhold = () => {
        if (content) replace([{ type: "text", text: WITHHELD }]);
        else output.output = WITHHELD;
      };
      if (r.code !== 0) return withhold();
      if (r.stdout.trim() === "") return;
      const mapped = await mapOut(tool, "after", r.stdout, context, content || undefined);
      if (content && mapped && Array.isArray(mapped.content)) {
        replace(mapped.content);
      } else if (!content && mapped && typeof mapped.output === "string") {
        output.output = mapped.output;
      } else {
        withhold();
      }
    },

    // A tool that throws skips tool.execute.after (an MCP error result is
    // thrown), so its error text is scanned here, before every model request.
    "experimental.chat.messages.transform": async (_input, output) => {
      const jobs = [];
      for (const message of (output && output.messages) || []) {
        for (const part of (message && message.parts) || []) {
          if (!part || part.type !== "tool" || !part.state || part.state.status !== "error") continue;
          if (typeof part.state.error !== "string") continue;
          const key = part.callID || part.id || null;
          const seen = key ? scannedErrors.get(key) : null;
          if (seen && (part.state.error === seen.from || part.state.error === seen.to)) {
            part.state.error = seen.to;
            continue;
          }
          const from = part.state.error;
          jobs.push(
            scanFailure(part.tool, from).then((to) => {
              if (key) scannedErrors.set(key, { from, to });
              part.state.error = to;
            }),
          );
        }
      }
      await Promise.all(jobs);
    },
  };
};
