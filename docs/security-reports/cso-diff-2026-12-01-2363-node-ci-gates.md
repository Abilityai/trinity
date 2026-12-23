# /cso --diff — feature/2363-node-ci-gates (abilityai/trinity#2363, abilityai/trinity#3598)

Date 2026-12-01 · cso 1.2.3 · daily gate · diff against `dev` at `ef329cfbf` · not a full run.

Scope: five CI workflows (`mcp-server-test.yml`, `helper-mcp-test.yml`, `publish-helper-mcp.yml`, `frontend-build.yml`, `frontend-e2e.yml`), one new CI helper (`scripts/ci/node_test_floor.py`), one new static guard and one edited one under `tests/unit/`, and documentation. No product code, image, dependency, migration or compose file changes.

## Findings

None.

## Checked and clean

- **The new step runs repository code with no more reach than the step it replaces.** `python3 "$GITHUB_WORKSPACE/scripts/ci/node_test_floor.py" npm test` runs in two `pull_request` / `push` workflows whose token is `contents: read` and which read no secret. The script comes from the same checkout as the `npm test` it wraps, so a pull request that can change one can already change the other. It starts the command from an argument list (no shell), and adds no network call.
- **No expression injection.** No added workflow line contains a `${{ }}` expression; the workspace path is read as a shell variable. No `pull_request_target` trigger exists in the five workflows.
- **Failure direction, stated.** The wrapper returns the wrapped command's own exit code when it is non-zero, and exits 1 when the run reports zero tests or prints no readable summary. It is a wrapper and not a pipe because a `run:` step without an explicit shell has no `pipefail`, which would report the pipe's last command and turn a failing suite green. The guard asserts the wrapped line carries no `|| true` and the workflow no `continue-on-error`.
- **Publish workflow.** `publish-helper-mcp.yml` (the only changed workflow with a write token and `id-token: write`) gains two comment lines. Its triggers, permissions and steps are unchanged, and a workflow-file edit is outside its `src/helper-mcp/**` path filter.
- **Runtime bump.** Frontend CI moves from Node 20, which is past end-of-life and receives no security fixes, to Node 26, the line the published image builds on. `actions/setup-node` fetches it the same way as before. Cache keys stay lockfile-based; no cache scope is newly shared with a publish job.
- **Guard coverage widened, none removed.** The two allowlist entries that exempted the frontend workflows from the end-of-life guard are deleted, so that guard now covers every Node declaration with no exemption.
- **Secrets:** no known-prefix, e-mail or private-address hit in the added lines or new files.
- **Hidden characters:** none in the changed text files.
- **Enterprise-docs guard:** no hit on added documentation lines.
- **Dependencies, Dockerfiles, agent-shipped files, application code:** no file of those kinds changed.
- **Unit tier:** 326 guard-shaped files with CI's flags: 13,513 passed. The 98 red ids are identical on the merge-base (see coverage gaps).

## Coverage gaps

- No Docker pass: the diff changes no image, dependency or compose file, and the stack was not booted on the audit host.
- The workflows were not executed on GitHub before this report. YAML parsing, the static guard and host runs of both Node suites through the wrapper stand in for it; the pull request's own runs are the first real execution, including the first on Node 22 (MCP packages) and Node 26 (frontend).
- zizmor and actionlint are not installed on the audit host; the Phase 4 set was walked by hand over the five changed workflows only. Pre-existing properties of those files outside the changed lines (action pinning, `persist-credentials` defaults) were not re-audited.
- 98 unit ids are red on the audit host and red identically on the merge-base: the local environment lacks one Python package the backend imports and carries an older pin of another.
- No dependency scanner ran, because no dependency changed.
- No independent verifier ran, because there is no finding to verify. Two independent reviewers read the plan before the code was written; their findings are folded into the change.
