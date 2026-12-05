"""Guard tests for #4802: unit tier must never reach the real Docker daemon."""

import types
import pytest


def test_real_docker_client_is_blocked_in_unit_tier():
    docker = pytest.importorskip("docker")
    with pytest.raises(RuntimeError, match="real Docker daemon"):
        docker.from_env()
    with pytest.raises(RuntimeError, match="real Docker daemon"):
        docker.DockerClient()


def test_forbid_real_docker_helper_raises():
    from conftest import _forbid_real_docker

    with pytest.raises(RuntimeError, match="real Docker daemon"):
        _forbid_real_docker()


def test_guard_patches_docker_module_attrs(monkeypatch):
    from conftest import _forbid_real_docker

    fake_docker = types.SimpleNamespace(
        from_env=lambda: "real",
        DockerClient=lambda: "real",
    )
    monkeypatch.setattr(fake_docker, "from_env", _forbid_real_docker)
    monkeypatch.setattr(fake_docker, "DockerClient", _forbid_real_docker)
    with pytest.raises(RuntimeError, match="#4802"):
        fake_docker.from_env()
    with pytest.raises(RuntimeError, match="#4802"):
        fake_docker.DockerClient()
