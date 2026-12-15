## 2026-12-15 — pattern — Prove that several assemblers of one artifact agree by running them on the same state, not by reading their source
**Context**: #3633. Four sites build an agent container's env (create, config-drift recreate, #1559 rebuild-from-nothing, system-agent create). Five per-property guards existed (#1811 literal-key scan, #2541, ent#109 writer set, #3590 writer set, #1871). One runtime test drove all four with Docker and the DB faked, over one persisted state, and found five live divergences at its first run:
- rebuild set no `GH_TOKEN`/`GITHUB_TOKEN` (#1574);
- rebuild set no `GEMINI_API_KEY`;
- the system agent's create baked no guardrails and no run limits, so its first start recreated it;
- rebuild set no `GIT_WORKING_BRANCH`/`GIT_UPSTREAM_REPO`;
- rebuild cleared `ANTHROPIC_API_KEY` for every non-Claude runtime, while create set it and `check_api_key_env_matches` demands it. A recovered Gemini/Codex/OpenCode agent was therefore recreated on every start.

The source scans were green throughout, because each guard pinned only the key that had last bitten.

**Lesson**:
1. For any "N places build the same thing" class, the first guard is a **runtime parity test**: drive every builder on the same state and diff the outputs. It finds divergences nobody has named yet.
2. Add three assertions that a create-vs-create diff misses:
   - a recreate of a freshly created artifact is a **fixed point**, and running it twice equals running it once;
   - keys nobody owns pass through byte-identical. Seed the prior with image ENV, an operator key and a retired key; a seed of the create output alone hides a wrong pop.
   - every **drift predicate** holds on every builder's output. A predicate a builder cannot satisfy is an infinite recreate loop, invisible to any env diff.
3. Once the parity test exists, the structural guard pins the **API surface** (who calls the builder, which docker calls pass `environment=`, no env mutation outside the builder), not key names.
4. When the drift path must keep values it cannot re-derive, make **KEEP** a declared verdict in the contract. Hand-written "pop it, then put the old value back" reintroduces the omission class on exactly the token path that needs it most.
