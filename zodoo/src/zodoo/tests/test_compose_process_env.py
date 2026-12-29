"""`docker compose run`/`exec` must get BUILDX_BAKE_ENTITLEMENTS_FS=0 in its
own process environment.

With docker compose >= 5, `run` builds a missing image through `buildx bake`.
Bake reads BUILDX_BAKE_ENTITLEMENTS_FS from the compose process, not from the
`-e` flags that go into the container. Without it, a restore on a fresh CICD
branch failed in `odoo-bin neutralize` with "additional privileges requested:
pass --allow=fs.read=...".
"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from zodoo import tools

dcrun = getattr(tools, "__dcrun")
dcexec = getattr(tools, "__dcexec")


@pytest.fixture
def captured(monkeypatch):
    calls = []

    class FakePopen:
        def __init__(self, cmd, **kwargs):
            calls.append(kwargs)
            self.stdout = SimpleNamespace(readline=lambda: b"")
            self.returncode = 0

        def communicate(self):
            return None

        def wait(self):
            return 0

    def fake_run(cmd, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(returncode=0)

    def fake_check_output(cmd, **kwargs):
        calls.append(kwargs)
        return b""

    monkeypatch.delenv("BUILDX_BAKE_ENTITLEMENTS_FS", raising=False)
    monkeypatch.setattr(tools, "ensure_project_name", lambda config: None)
    monkeypatch.setattr(
        tools, "__get_cmd", lambda config, **kw: ["docker", "compose"]
    )
    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(subprocess, "call", fake_run)
    return calls


def _assert_bake_env(calls):
    assert calls, "no subprocess call captured"
    env = calls[-1].get("env")
    assert env is not None, "compose process got no explicit env"
    assert env.get("BUILDX_BAKE_ENTITLEMENTS_FS") == "0"


def test_dcrun_returnproc_passes_bake_env(captured):
    dcrun(None, ["odoo", "true"], env={"DBNAME": "x"}, returnproc=True)
    _assert_bake_env(captured)


def test_dcrun_check_output_passes_bake_env(captured):
    dcrun(None, ["odoo", "true"])
    _assert_bake_env(captured)


def test_dcrun_interactive_passes_bake_env(captured):
    dcrun(None, ["odoo", "true"], interactive=True, pass_stdin="")
    _assert_bake_env(captured)


def test_dcexec_passes_bake_env(captured):
    dcexec(None, ["true"], interactive=False)
    _assert_bake_env(captured)


def test_container_env_stays_out_of_compose_process(captured):
    dcrun(None, ["odoo", "true"], env={"DBNAME": "only_for_container"})
    assert captured[-1]["env"].get("DBNAME") != "only_for_container"


@pytest.mark.parametrize("exported, expected", [(None, "1"), ("0", "0")])
def test_buildkit_can_be_switched_off(
    captured, monkeypatch, exported, expected
):
    """The docker-compatible API of podman has no BuildKit; an exported
    DOCKER_BUILDKIT=0 has to survive. Without it BuildKit stays on."""
    monkeypatch.delenv("DOCKER_BUILDKIT", raising=False)
    if exported is not None:
        monkeypatch.setenv("DOCKER_BUILDKIT", exported)
    dcrun(None, ["odoo", "true"])
    assert captured[-1]["env"]["DOCKER_BUILDKIT"] == expected


@pytest.mark.parametrize("exported, expected", [(None, "1"), ("0", "0")])
def test_buildkit_setting_reaches_the_build(monkeypatch, exported, expected):
    from zodoo import lib_control_with_docker as lcd

    monkeypatch.delenv("DOCKER_BUILDKIT", raising=False)
    if exported is not None:
        monkeypatch.setenv("DOCKER_BUILDKIT", exported)
    for name in (
        "_check_docker_build_tooling",
        "_ensure_prebuilt_python_image",
        "_ensure_base_image_for_build",
    ):
        monkeypatch.setattr(lcd, name, lambda *a, **kw: None)
    seen = []
    monkeypatch.setattr(
        lcd,
        "_build_with_network_retry",
        lambda config, options, machines, env: seen.append(env),
    )
    config = SimpleNamespace(verbose=False, odoo_version="17.0")
    lcd.build(None, config, platform="linux/amd64")
    assert seen[0]["DOCKER_BUILDKIT"] == expected


@pytest.mark.parametrize("exported, expected", [(None, "1"), ("0", "0")])
def test_buildkit_setting_reaches_compose_config(
    monkeypatch, exported, expected
):
    from zodoo import consts, lib_composer

    monkeypatch.delenv("DOCKER_BUILDKIT", raising=False)
    if exported is not None:
        monkeypatch.setenv("DOCKER_BUILDKIT", exported)
    monkeypatch.setattr(
        consts, "_resolve_docker_compose_bin", lambda: ["docker", "compose"]
    )
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(kwargs["env"])
        return SimpleNamespace(stdout="services: {}\n", returncode=0)

    monkeypatch.setattr(lib_composer.subprocess, "run", fake_run)
    getattr(lib_composer, "__run_docker_compose_config")(
        SimpleNamespace(project_name="demo"), [{"services": {}}], {}
    )
    assert seen[0]["DOCKER_BUILDKIT"] == expected
