"""A dead build cache must not break a build.

Two failures seen in the field:

* the cache containers were created with restart policy "no" and stayed
  down after they exited; every build then failed in apt-get with
  "connection refused" against APT_PROXY_IP;
* on a rootless docker runner the cache could not bind APT_PROXY_IP at all
  and apt-get timed out against it.

The apt proxy is only an accelerator. These tests pin that apt in the build
falls back to direct downloads when the cache does not answer, and that the
cache containers come back on their own.
"""

from __future__ import annotations

import shutil
import socket
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from zodoo import lib_cached_build
from zodoo.lib_composer import remove_comments_not_snippets

SNIPPET = Path(__file__).resolve().parents[4] / "common_snippets" / "apt_proxy"


def _proxy_run_command():
    """The shell command of the RUN that sets up the apt proxy."""
    lines = remove_comments_not_snippets(SNIPPET.read_text().splitlines())
    text = "\n".join(lines).replace("\\\n", " ")
    runs = [
        line[len("RUN ") :]
        for line in text.splitlines()
        if line.startswith("RUN ") and "01proxy" in line
    ]
    assert len(runs) == 1, runs
    return runs[0]


def _setup_proxy(tmp_path, apt_proxy_ip):
    settings = tmp_path / "container_settings"
    settings.write_text(f'export APT_PROXY_IP="{apt_proxy_ip}"\n')
    detect = tmp_path / "zodoo-apt-proxy"
    aptconf = tmp_path / "01proxy"
    cmd = (
        _proxy_run_command()
        .replace("/opt/container_settings", str(settings))
        .replace("/usr/local/bin/zodoo-apt-proxy", str(detect))
        .replace("/etc/apt/apt.conf.d/01proxy", str(aptconf))
    )
    subprocess.run(["sh", "-c", cmd], check=True)
    return aptconf, detect


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.skipif(
    not (shutil.which("bash") and shutil.which("timeout")),
    reason="needs bash and timeout like the Debian build images",
)
def test_apt_goes_direct_when_the_cache_does_not_answer(tmp_path):
    port = _free_port()
    aptconf, detect = _setup_proxy(tmp_path, f"127.0.0.1:{port}")

    conf = aptconf.read_text()
    # A fixed proxy makes apt fail as soon as the cache is down.
    assert 'Acquire::http::Proxy "' not in conf
    assert f'Acquire::http::Proxy-Auto-Detect "{detect}"' in conf

    out = subprocess.run(
        [str(detect)], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "DIRECT"

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))
        sock.listen(1)
        out = subprocess.run(
            [str(detect)], capture_output=True, text=True, check=True
        )
    assert out.stdout.strip() == f"http://127.0.0.1:{port}"


def test_no_apt_proxy_leaves_no_proxy_config(tmp_path):
    (tmp_path / "01proxy").write_text("stale from the base image")
    aptconf, detect = _setup_proxy(tmp_path, "ignore")
    assert not aptconf.exists()
    assert not detect.exists()


def _docker_calls(running):
    calls = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(cmd)
        stdout = ""
        if cmd[:2] == ["docker", "ps"] and "-a" not in cmd and running:
            stdout = "abc123\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    config = mock.Mock(NO_START_APT_PROXY=False)
    with mock.patch.object(
        lib_cached_build.subprocess, "run", side_effect=fake_run
    ), mock.patch.object(lib_cached_build, "create_network"):
        lib_cached_build.start_container(
            config,
            "squid-deb-proxy",
            "squid-deb-cacher-zodoo",
            None,
            network="aptcache-net",
            port_mapping="127.0.0.1:3142:8000",
        )
    return calls


def test_cache_container_restarts_by_itself():
    calls = _docker_calls(running=False)
    runs = [c for c in calls if c[:2] == ["docker", "run"]]
    assert len(runs) == 1
    cmd = runs[0]
    assert cmd[cmd.index("--restart") + 1] == "unless-stopped"


def test_running_cache_container_gets_the_restart_policy():
    calls = _docker_calls(running=True)
    assert [
        "docker",
        "update",
        "--restart",
        "unless-stopped",
        "squid-deb-proxy",
    ] in calls
    assert not [c for c in calls if c[:2] == ["docker", "run"]]
