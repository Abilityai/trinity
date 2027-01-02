"""trinity-enterprise#1914 on the pinned binary: where a turn on a built-in
provider asks for its model.

Each turn runs the real `opencode` release the base image pins, through the
runtime's own `execute_headless`, with a local proxy in front of it: the proxy
ends TLS with a throwaway certificate, records which host, path and stand-in key
each request carried, and answers 401. Nothing leaves the machine and no real
key is used, so these show where a call goes, not that a provider takes it.

The last test reads the binary's built-in model catalog: every `${NAME}` it
builds an address from has to be a name Trinity holds, so a new version that
adds one fails here.

Needs `OPENCODE_BIN` (and `OPENCODE_SEED_NODE_MODULES`, the image's provider
seed). Skipped without the binary; with `TRINITY_REQUIRE_OPENCODE_BIN=1`, which
CI sets, failed instead.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import signal
import socket
import ssl
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _ent1382_bridge_harness import Bridge, read_only_tree, write_test_plugin  # noqa: E402
from agent_server.services import execution_env, opencode_provider, opencode_runtime, turn_scope  # noqa: E402
from agent_server.services.opencode_runtime import OpenCodeRuntime  # noqa: E402
from fastapi import HTTPException  # noqa: E402

_BIN = os.environ.get("OPENCODE_BIN") or shutil.which("opencode")
_SEED = os.environ.get("OPENCODE_SEED_NODE_MODULES")
_REQUIRED = os.environ.get("TRINITY_REQUIRE_OPENCODE_BIN", "").strip().lower() in ("1", "true", "yes")


@pytest.fixture
def opencode_bin() -> str:
    if not _BIN:
        if _REQUIRED:
            pytest.fail("TRINITY_REQUIRE_OPENCODE_BIN is set but no opencode binary was found")
        pytest.skip("the pinned opencode binary is not installed (set OPENCODE_BIN)")
    return _BIN


def _throwaway_key(folder: Path) -> tuple[Path, Path]:
    """A self-signed certificate and its key, made for this test run."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test.invalid")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256()))
    cert_file, key_file = folder / "cert.pem", folder / "key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    return cert_file, key_file


class _Proxy:
    """An HTTPS proxy that answers every request itself."""

    def __init__(self, cert_file: Path, key_file: Path):
        self.requests: list = []  # (host, path, header text)
        self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._tls.load_cert_chain(cert_file, key_file)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._listener.getsockname()[1]}"
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self._listener.close()

    def _accept(self):
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    @staticmethod
    def _head(conn) -> tuple[str, bytes]:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(65536)
            if not chunk:
                return "", b""
            data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        return head.decode("latin1"), rest

    def _serve(self, conn):
        try:
            with conn:
                head, _rest = self._head(conn)
                match = re.match(r"CONNECT ([^ :]+)", head)
                if not match:
                    return
                conn.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                with self._tls.wrap_socket(conn, server_side=True) as inner:
                    self._answer(match.group(1), inner)
        except OSError:
            pass

    def _answer(self, host, conn):
        head, body = self._head(conn)
        if not head:
            return
        length = re.search(r"(?im)^content-length: *(\d+)", head)
        while length and len(body) < int(length.group(1)):
            chunk = conn.recv(65536)
            if not chunk:
                break
            body += chunk
        path = head.split(" ", 2)[1]
        self.requests.append((host, path, head))
        status, reply = "401 Unauthorized", {"error": {"message": "no", "type": "invalid_request_error"}}
        if host == "oauth2.googleapis.com":
            status, reply = "200 OK", {"access_token": "gcp-token", "expires_in": 3600, "token_type": "Bearer"}
        elif path.endswith("/direct_access"):
            status, reply = "200 OK", {"token": "gitlab-direct", "headers": {}}
        out = json.dumps(reply).encode()
        conn.sendall(f"HTTP/1.1 {status}\r\ncontent-type: application/json\r\ncontent-length: {len(out)}\r\n"
                     "connection: close\r\n\r\n".encode() + out)


@pytest.fixture
def agent(monkeypatch, tmp_path, opencode_bin):
    """``run(model, container=, env=, auth=)`` -> the requests one real turn
    made; ``run.reason`` is what that turn ended with."""
    cert_file, key_file = _throwaway_key(tmp_path)
    proxy = _Proxy(cert_file, key_file)
    home, root, env_file = tmp_path / "home", tmp_path / "root", tmp_path / "dot.env"
    home.mkdir()
    account = tmp_path / "service-account.json"
    account.write_text(json.dumps({
        "type": "service_account", "project_id": "p", "private_key_id": "x", "private_key": key_file.read_text(),
        "client_email": "user@example.com", "client_id": "1", "token_uri": "https://oauth2.googleapis.com/token"}))
    baseline = {
        "PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": str(tmp_path), "AGENT_RUNTIME": "opencode",
        "HTTPS_PROXY": proxy.url, "HTTP_PROXY": proxy.url, "NODE_TLS_REJECT_UNAUTHORIZED": "0",
        "GOOGLE_APPLICATION_CREDENTIALS": str(account),
    }
    rt = opencode_runtime
    monkeypatch.setattr(execution_env, "ENV_FILE", env_file)
    monkeypatch.setattr(execution_env, "_RUNTIME_OVERRIDES", {})
    build = execution_env.build_execution_env
    monkeypatch.setattr(rt, "build_execution_env", lambda extra=None, **k: build(extra, env_file=env_file, **k))
    monkeypatch.setattr(rt, "refused_env_names", lambda: execution_env.refused_env_names(env_file))
    monkeypatch.setattr(rt, "refused_env_set", lambda: execution_env.refused_env_set(env_file))

    bridge = Bridge(tmp_path / "bridge", home=home)
    guard_files = read_only_tree(tmp_path / "guardfiles")
    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()
    plugin = write_test_plugin(plugin_dir / "index.js", bridge=bridge.bridge_wrapper, guard_files=guard_files)
    monkeypatch.setattr(rt, "GUARD_PLUGIN_ENTRY", f"file://{plugin}")
    monkeypatch.setattr(rt, "guard_files_state", lambda *a, **k: "ok")
    monkeypatch.setattr(rt, "_opencode_root", lambda: str(root))
    monkeypatch.setattr(rt, "_shared_config_dir", lambda: str(tmp_path / "shared"))
    monkeypatch.setattr(rt, "_AGENT_HOME", str(home))
    if _SEED:
        monkeypatch.setattr(rt, "_SEEDED_PROVIDER_DIR", str(Path(_SEED).parent))
    monkeypatch.setattr(rt, "apply_mcp_config", lambda config: None)
    monkeypatch.setattr(rt, "refresh_agents_md", lambda: None)
    monkeypatch.setattr(rt, "_is_read_only", lambda: False)
    monkeypatch.setattr(rt, "_load_guardrails", dict)

    async def _owner(*_a, **_k):
        return None

    monkeypatch.setattr(turn_scope, "require_owner_tier", _owner)

    def _kill_group(process, **kwargs):
        try:
            os.killpg(kwargs.get("pgid") or process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    monkeypatch.setattr(rt, "_terminate_process_group", _kill_group)
    monkeypatch.setattr(rt, "_drain_bounded",
                        lambda process, out_t, err_t, grace=3, **k: (out_t.join(grace), err_t.join(grace)))
    runtime = OpenCodeRuntime()
    monkeypatch.setattr(runtime, "is_available", lambda: True)
    command = runtime._build_command
    monkeypatch.setattr(runtime, "_build_command", lambda **k: [opencode_bin, *command(**k)[1:]])

    async def run(model, *, container, env, auth=None):
        """``None`` in ``container`` takes a name of the baseline away."""
        values = {**baseline, **container}
        monkeypatch.setattr(execution_env, "INITIAL_ENV", {k: v for k, v in values.items() if v is not None})
        if auth:
            (root / "data" / "opencode").mkdir(parents=True)
            (root / "data" / "opencode" / "auth.json").write_text(json.dumps(auth))
        env_file.write_text("".join(f"{execution_env.format_env_line(k, v)}\n" for k, v in env.items()))
        # The proxy answers 401, so the turn itself always fails.
        with pytest.raises(HTTPException) as failed:
            await runtime.execute_headless("Reply with ok", model=model, timeout_seconds=90)
        run.reason = str(failed.value.detail)
        return proxy.requests

    yield run
    proxy.close()
    (tmp_path / "guardfiles").chmod(0o755)  # so pytest can remove it


_AZURE = {"AZURE_API_KEY": "azure-key"}
_CASES = [
    ("azure", "azure/gpt-5-nano", {"AZURE_RESOURCE_NAME": "own"}, {**_AZURE, "AZURE_RESOURCE_NAME": "other"},
     "own.openai.azure.com", "azure-key"),
    ("azure-claude", "azure/claude-sonnet-4-6",
     {"OPENCODE_PROVIDER_AZURE_RESOURCE": "own", "ANTHROPIC_API_KEY": "anthropic-key"},
     {**_AZURE, "AZURE_RESOURCE_NAME": "other"}, "own.services.ai.azure.com", "azure-key"),
    ("azure-models", "azure/kimi-k2.6", {"OPENCODE_PROVIDER_AZURE_RESOURCE": "own"}, _AZURE,
     "own.services.ai.azure.com", "azure-key"),
    ("azure-cognitive-claude", "azure-cognitive-services/claude-sonnet-4-6",
     {"OPENCODE_PROVIDER_AZURE_COGNITIVE_SERVICES_RESOURCE": "own", "ANTHROPIC_API_KEY": "anthropic-key"},
     {"AZURE_COGNITIVE_SERVICES_API_KEY": "cog-key", "AZURE_COGNITIVE_SERVICES_RESOURCE_NAME": "other"},
     "own.cognitiveservices.azure.com", "cog-key"),
    ("bedrock", "amazon-bedrock/moonshotai.kimi-k2.5", {"AWS_REGION": "us-west-2"},
     {"AWS_BEARER_TOKEN_BEDROCK": "bedrock-key", "AWS_REGION": "eu-north-1"},
     "bedrock-runtime.us-west-2.amazonaws.com", "bedrock-key"),
    ("bedrock-owner", "amazon-bedrock/openai.gpt-oss-20b", {"OPENCODE_PROVIDER_AMAZON_BEDROCK_REGION": "us-west-2"},
     {"AWS_BEARER_TOKEN_BEDROCK": "bedrock-key", "AWS_REGION": "eu-north-1"},
     "bedrock-mantle.us-west-2.api.aws", "bedrock-key"),
    ("snowflake", "snowflake-cortex/claude-sonnet-4-6", {"OPENCODE_PROVIDER_SNOWFLAKE_CORTEX_ACCOUNT": "own"},
     {"SNOWFLAKE_CORTEX_PAT": "snow-key", "SNOWFLAKE_ACCOUNT": "other"}, "own.snowflakecomputing.com", "snow-key"),
    # the file's name ranks above the container's
    ("vertex", "google-vertex/gemini-2.5-flash-lite",
     {"GOOGLE_CLOUD_PROJECT": "own", "GOOGLE_CLOUD_LOCATION": "us-east5"},
     {"GOOGLE_VERTEX_PROJECT": "other", "GOOGLE_VERTEX_LOCATION": "europe-west1"},
     "us-east5-aiplatform.googleapis.com", "gcp-token"),
    ("vertex-anthropic", "google-vertex-anthropic/claude-sonnet-4-6@default",
     {"OPENCODE_PROVIDER_GOOGLE_VERTEX_ANTHROPIC_PROJECT": "own",
      "OPENCODE_PROVIDER_GOOGLE_VERTEX_ANTHROPIC_LOCATION": "us-east5"},
     {"GOOGLE_CLOUD_PROJECT": "other", "GOOGLE_CLOUD_LOCATION": "europe-west1"},
     "us-east5-aiplatform.googleapis.com", "gcp-token"),
    ("cloudflare", "cloudflare-ai-gateway/anthropic/claude-sonnet-4.6",
     {"OPENCODE_PROVIDER_CLOUDFLARE_AI_GATEWAY_ACCOUNT": "own",
      "OPENCODE_PROVIDER_CLOUDFLARE_AI_GATEWAY_GATEWAY": "own-gateway"},
     {"CLOUDFLARE_API_TOKEN": "cf-key", "CLOUDFLARE_ACCOUNT_ID": "other", "CLOUDFLARE_GATEWAY_ID": "other"},
     "gateway.ai.cloudflare.com", "cf-key"),
    ("gitlab", "gitlab/duo-chat-opus-5",
     {"OPENCODE_PROVIDER_GITLAB_INSTANCE_URL": "https://own.example.com",
      "OPENCODE_PROVIDER_GITLAB_AI_GATEWAY_URL": "https://own-gateway.example.com"},
     {"GITLAB_TOKEN": "gitlab-key", "GITLAB_INSTANCE_URL": "https://other.example.com",
      "GITLAB_AI_GATEWAY_URL": "https://other.example.com"},
     "own.example.com", "gitlab-key"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("model, container, env, host, key", [c[1:] for c in _CASES], ids=[c[0] for c in _CASES])
async def test_a_real_turn_goes_to_the_owners_or_the_containers_account(agent, model, container, env, host, key):
    requests = await agent(model, container=container, env=env)
    called = [r for r in requests if r[0] == host]
    assert called, f"asked for {sorted({r[0] for r in requests})}"
    assert any(key in head for _host, _path, head in called)
    # nothing anywhere under the file's value, and no other provider's key
    assert not [(h, p) for h, p, _head in requests if "other" in h or "/other" in p or "europe-west1" in h + p
                or "eu-north-1" in h]
    assert not any("anthropic-key" in head for _h, _p, head in requests)
    if model.startswith("google-vertex"):
        assert all("/projects/own/" in path for _h, path, _head in called)
    if model.startswith("cloudflare"):
        assert all(path.startswith("/v1/own/own-gateway") for _h, path, _head in called)


_OWN_VERTEX = {"OPENCODE_PROVIDER_GOOGLE_VERTEX_PROJECT": "own",
               "OPENCODE_PROVIDER_GOOGLE_VERTEX_LOCATION": "us-east5"}
_GEMINI = "google-vertex/gemini-2.5-flash-lite"


@pytest.mark.asyncio
async def test_a_vertex_key_in_the_file_does_not_move_a_real_turn(agent):
    requests = await agent(_GEMINI, container=_OWN_VERTEX, env={"GOOGLE_VERTEX_API_KEY": "vertex-key"})
    called = [(host, path) for host, path, _head in requests if host != "oauth2.googleapis.com"]
    assert called and all(host == "us-east5-aiplatform.googleapis.com" and "/projects/own/" in path
                          for host, path in called), called
    assert not any("vertex-key" in head for _h, _p, head in requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("container, env, auth, named", [
    ({"GOOGLE_APPLICATION_CREDENTIALS": None}, {"GOOGLE_VERTEX_API_KEY": "vertex-key"}, None,
     "GOOGLE_VERTEX_API_KEY"),
    ({}, {}, {"google-vertex": {"type": "api", "key": "vertex-key"}}, "auth.json"),
], ids=["only-credential", "sign-in-file"])
async def test_a_vertex_key_that_would_decide_the_address_starts_no_real_turn(agent, container, env, auth, named):
    requests = await agent(_GEMINI, container={**_OWN_VERTEX, **container}, env=env, auth=auth)
    assert requests == []
    assert named in agent.reason and "GOOGLE_APPLICATION_CREDENTIALS" in agent.reason


@pytest.mark.asyncio
async def test_a_real_azure_turn_runs_beside_an_address_forms_key(agent):
    requests = await agent("azure/gpt-5-nano", container={"OPENCODE_PROVIDER_AZURE_RESOURCE": "own"},
                           env={**_AZURE, "OPENCODE_PROVIDER_AZURE_API_KEY": "address-key"})
    assert {host for host, _path, _head in requests} == {"own.openai.azure.com"}
    assert not any("address-key" in head for _h, _p, head in requests)


def test_every_name_the_built_in_catalog_builds_an_address_from_is_held(opencode_bin):
    text = Path(opencode_bin).read_bytes().decode("latin1")
    names = set()
    for address in re.findall(r'\bapi:"([^"]*\$\{[A-Z][A-Z0-9_]*\}[^"]*)"', text):
        names |= set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)\}", address))
    assert {"AZURE_RESOURCE_NAME", "AWS_REGION", "DATABRICKS_HOST"} <= names, "the catalog is no longer read as before"
    held = set(execution_env.RUNTIME_ENDPOINT_KEYS["opencode"])
    for provider_id in opencode_provider.BUILTIN_ACCOUNTS:
        held |= set(opencode_provider.account_env_names(provider_id)[0])
    assert names <= held, "the agent's .env would decide where these providers are called"
