"""Rootless docker: the container's root is the host user, not uid 0.

Under rootless docker, uid 0 inside a container maps to the unprivileged host
user who runs the daemon; every other container uid maps to a subuid range
nobody on the host owns. Our entrypoint renames `odoo` to OWNER_UID - with the
usual OWNER_UID=<host uid> that gives e.g. 1001 inside, which is subuid 166537
outside. The entrypoint's `chown -R` on /opt/run then hands the run directory
to that subuid, and the zodoo CLI on the host gets PermissionError on
~/.odoo/run/<project>/proxy_exchange.

The fix runs Odoo as root inside the container (OWNER_UID=0, no sudo to odoo)
and keeps the host side chowning to the real host user. Found on a pool VM
with one unix user per instance, 25.09.2026.
"""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from .. import lib_composer
from .. import settings as settings_mod
from ..settings import _apply_docker_rootless
from ..settings import _check_owner_uid
from ..settings import host_owner_uid

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT / "odoo" / "bin"))

from reuid import needs_chown_to_owner  # noqa: E402
from reuid import plan_uid_change  # noqa: E402


def _docker_info(monkeypatch, stdout="", returncode=0, raises=None):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if raises:
            raise raises
        return subprocess.CompletedProcess(cmd, returncode, stdout, "")

    monkeypatch.setattr(settings_mod.subprocess, "run", fake_run)
    return calls


class TestApplyDockerRootless:
    def test_rootless_forces_container_root_and_no_sudo(self, monkeypatch):
        _docker_info(monkeypatch, raises=AssertionError("must not detect"))
        settings = {"DOCKER_ROOTLESS": "1", "OWNER_UID": 1001}
        _apply_docker_rootless(settings)
        assert str(settings["OWNER_UID"]) == "0"
        assert str(settings["ODOO_SUDO_CMD"]) == "0"

    def test_explicit_off_is_left_alone(self, monkeypatch):
        _docker_info(monkeypatch, raises=AssertionError("must not detect"))
        settings = {"DOCKER_ROOTLESS": "0", "OWNER_UID": 1000}
        _apply_docker_rootless(settings)
        assert settings["OWNER_UID"] == 1000
        assert "ODOO_SUDO_CMD" not in settings

    def test_detected_when_not_set(self, monkeypatch):
        calls = _docker_info(
            monkeypatch,
            stdout='["name=seccomp,profile=builtin","name=rootless","name=cgroupns"]\n',
        )
        settings = {"OWNER_UID": 1001}
        _apply_docker_rootless(settings)
        assert calls and calls[0][:2] == ["docker", "info"]
        assert settings["DOCKER_ROOTLESS"] == "1"
        assert str(settings["OWNER_UID"]) == "0"

    def test_rootful_daemon_detected_as_off(self, monkeypatch):
        _docker_info(
            monkeypatch,
            stdout='["name=apparmor","name=seccomp,profile=builtin"]\n',
        )
        settings = {"OWNER_UID": 1000}
        _apply_docker_rootless(settings)
        assert settings["DOCKER_ROOTLESS"] == "0"
        assert settings["OWNER_UID"] == 1000

    @pytest.mark.parametrize(
        "kw",
        [
            {"raises": FileNotFoundError("docker")},
            {"raises": subprocess.TimeoutExpired("docker", 15)},
            {"returncode": 1},
        ],
    )
    def test_no_answer_from_docker_means_off(self, monkeypatch, kw):
        _docker_info(monkeypatch, **kw)
        settings = {"OWNER_UID": 1000}
        _apply_docker_rootless(settings)
        assert settings["DOCKER_ROOTLESS"] == "0"
        assert settings["OWNER_UID"] == 1000


class TestCheckOwnerUidRootless:
    def test_zero_is_fine_under_rootless(self):
        _check_owner_uid({"OWNER_UID": 0, "DOCKER_ROOTLESS": "1"})


class TestHostOwnerUid:
    def test_rootless_host_side_is_the_calling_user(self, monkeypatch):
        monkeypatch.setattr(settings_mod.os, "getuid", lambda: 1001)
        assert (
            host_owner_uid({"OWNER_UID": "0", "DOCKER_ROOTLESS": "1"}) == 1001
        )

    def test_otherwise_it_is_owner_uid(self, monkeypatch):
        monkeypatch.setattr(settings_mod.os, "getuid", lambda: 4711)
        assert host_owner_uid({"OWNER_UID": "1000"}) == 1000


class TestPrepareFilesystem:
    """The one host-side chown that read OWNER_UID raw - with 0 that is a
    `sudo chown` to real root, which the pool user may not do."""

    def test_run_dirs_go_to_the_host_user(self, monkeypatch, tmp_path):
        settings_file = tmp_path / "settings"
        settings_file.write_text("OWNER_UID=0\nDOCKER_ROOTLESS=1\n")
        run_dir = tmp_path / "run"
        config = SimpleNamespace(
            files={"settings": settings_file}, dirs={"run": run_dir}
        )
        owners = []
        monkeypatch.setattr(
            lib_composer,
            "__try_to_set_owner",
            lambda uid, path: owners.append(uid),
        )
        monkeypatch.setattr(os, "getuid", lambda: 1001)
        lib_composer._prepare_filesystem(config)
        assert owners and set(owners) == {1001}


class TestPlanUidChange:
    """entrypoint.py: which uid `odoo` gets inside the container."""

    def test_zero_leaves_everything_as_is(self):
        # Rootless: Odoo runs as root, nothing is renamed. Renaming root
        # would also hit PID 1 (see reuid.owns_pid1).
        assert plan_uid_change(0, odoo_uid=1000) is None

    def test_host_uid_is_taken_over(self):
        assert plan_uid_change(1001, odoo_uid=1000) == (1000, 1001)

    def test_same_uid_is_a_noop(self):
        assert plan_uid_change(1000, odoo_uid=1000) is None

    def test_system_uids_are_shifted_out_of_the_way(self):
        # unchanged behaviour for uids below 1000
        assert plan_uid_change(501, odoo_uid=1000) == (501, 29499)


class TestRunDirChownUnderRootless:
    """odoo/bin/tools.py prepare_run_shared: root-owned dirs to OWNER_UID.

    Under rootless the run dir is root's (= the host user), and OWNER_UID is
    0. A `chown -R 0:0 /opt/run` on every odoo start took pgbackrest.logs and
    pgbackrest/cert away from uid 999 again: pgBackRest wrote no log file
    ("unable to open log file ... Permission denied").
    """

    def test_rootless_leaves_root_owned_dirs_alone(self):
        assert needs_chown_to_owner(path_uid=0, owner_uid=0) is False

    def test_root_owned_dir_goes_to_the_host_user(self):
        assert needs_chown_to_owner(path_uid=0, owner_uid=1000) is True

    def test_dir_already_owned_is_not_touched(self):
        assert needs_chown_to_owner(path_uid=1000, owner_uid=1000) is False

    def test_prepare_run_shared_asks_the_helper(self):
        # tools.py only imports inside a container (it reads the project at
        # import time), so check the wiring in the source instead.
        import ast

        tree = ast.parse((REPO_ROOT / "odoo" / "bin" / "tools.py").read_text())
        fn = next(
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef)
            and n.name == "prepare_run_shared"
        )
        calls = {
            n.func.id
            for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        }
        assert "needs_chown_to_owner" in calls


class TestOwnDaemonForCronjobs:
    """cronjobs drives pgbackrest, offsite and the restart watchdog through
    the docker socket. Under rootless the hard-wired /var/run/docker.sock is
    the ROOT daemon - inside the container owned by nobody, permission
    denied - so every backup job out of cron failed (VM 77240, 26.09.2026).
    """

    ROOTFUL = {
        "DOCKER_SOCKET": "/var/run/docker.sock",
        "DOCKER_DATA_ROOT": "/var/lib/docker",
    }

    def test_rootless_points_at_the_own_daemon(self, monkeypatch):
        monkeypatch.setenv("DOCKER_HOST", "unix:///run/user/1001/docker.sock")
        _docker_info(monkeypatch, stdout="/home/kunde2/.local/share/docker\n")
        settings = {"DOCKER_ROOTLESS": "1", "OWNER_UID": 1001, **self.ROOTFUL}
        _apply_docker_rootless(settings)
        assert settings["DOCKER_SOCKET"] == "/run/user/1001/docker.sock"
        assert (
            settings["DOCKER_DATA_ROOT"] == "/home/kunde2/.local/share/docker"
        )

    def test_without_docker_host_the_runtime_dir_socket(self, monkeypatch):
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1002")
        _docker_info(monkeypatch, returncode=1)
        monkeypatch.setattr(
            settings_mod.Path, "home", lambda: Path("/home/k3")
        )
        settings = {"DOCKER_ROOTLESS": "1", **self.ROOTFUL}
        _apply_docker_rootless(settings)
        assert settings["DOCKER_SOCKET"] == "/run/user/1002/docker.sock"
        assert settings["DOCKER_DATA_ROOT"] == "/home/k3/.local/share/docker"

    def test_explicit_paths_are_kept(self, monkeypatch):
        _docker_info(monkeypatch, raises=AssertionError("must not ask"))
        settings = {
            "DOCKER_ROOTLESS": "1",
            "DOCKER_SOCKET": "/srv/d.sock",
            "DOCKER_DATA_ROOT": "/srv/docker",
        }
        _apply_docker_rootless(settings)
        assert settings["DOCKER_SOCKET"] == "/srv/d.sock"
        assert settings["DOCKER_DATA_ROOT"] == "/srv/docker"

    def test_rootful_keeps_the_defaults(self, monkeypatch):
        _docker_info(monkeypatch, raises=AssertionError("must not ask"))
        settings = {"DOCKER_ROOTLESS": "0", **self.ROOTFUL}
        _apply_docker_rootless(settings)
        assert settings == {"DOCKER_ROOTLESS": "0", **self.ROOTFUL}

    def test_cronjobs_mounts_the_configured_daemon(self):
        import yaml

        yml = yaml.safe_load(
            (REPO_ROOT / "cronjobs" / "docker-compose.yml").read_text()
        )
        volumes = yml["services"]["cronjobs"]["volumes"]
        assert "${DOCKER_SOCKET}:/var/run/docker.sock" in volumes
        assert "${DOCKER_DATA_ROOT}:/var/lib/docker" in volumes
        assert not any(v.startswith("/var/run/docker.sock") for v in volumes)

    def test_defaults_are_the_rootful_paths(self):
        text = (REPO_ROOT / "cronjobs" / "default.settings").read_text()
        assert "DOCKER_SOCKET=/var/run/docker.sock" in text.splitlines()
        assert "DOCKER_DATA_ROOT=/var/lib/docker" in text.splitlines()

    @pytest.mark.parametrize(
        "path, mounts_data_root",
        [
            ("coding/docker-compose.yml", False),
            ("console/docker-compose.yml", True),
            ("console/docker-compose.run_devmode.yml", False),
            ("cronjobshell/docker-compose.yml", True),
            ("dashboard/docker-compose.yml", False),
            ("robot/docker-compose.yml", True),
            ("vscode/docker-compose.yml", True),
        ],
    )
    def test_other_services_mount_the_configured_daemon(
        self, path, mounts_data_root
    ):
        """These had the root daemon's paths hard-wired, too."""
        import yaml

        yml = yaml.safe_load((REPO_ROOT / path).read_text())
        sources = {}
        for service in yml["services"].values():
            for volume in service.get("volumes") or []:
                source, _, target = str(volume).rpartition(":")
                if target == "ro":
                    source, _, target = source.rpartition(":")
                sources.setdefault(target, set()).add(source)

        assert sources["/var/run/docker.sock"] == {"${DOCKER_SOCKET}"}
        assert sources.get("/var/lib/docker") == (
            {"${DOCKER_DATA_ROOT}"} if mounts_data_root else None
        )

    def test_defaults_do_not_need_the_cronjobs_service(self, tmp_path):
        """The defaults live in cronjobs/default.settings; the other services
        need them with RUN_CRONJOBS=0 as well."""
        (tmp_path / "home").mkdir()
        user = tmp_path / "home" / "settings"
        user.write_text("RUN_CRONJOBS=0\n")
        config = SimpleNamespace(
            dirs={"odoo_home": tmp_path / "home", "images": REPO_ROOT},
            files={},
            restrict={"settings": [user]},
            verbose=False,
        )
        out = tmp_path / "merged"
        out.touch()
        settings_mod._make_settings_file(
            out, settings_mod._collect_settings_files(config)
        )
        merged = out.read_text().splitlines()
        assert "RUN_CRONJOBS=0" in merged
        assert "DOCKER_SOCKET=/var/run/docker.sock" in merged
        assert "DOCKER_DATA_ROOT=/var/lib/docker" in merged


@pytest.mark.parametrize("rootless", ["0", "1"])
def test_console_has_no_links_with_a_rootless_daemon(rootless, monkeypatch):
    """Podman rejects container links; the default compose file stays as it is."""
    source = (
        Path(__file__).resolve().parents[4] / "console" / "__after_compose.py"
    )
    if not source.exists():
        pytest.skip(f"{source} not available")
    spec = importlib.util.spec_from_file_location(
        "console_after_compose", source
    )
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    monkeypatch.setattr(hook.shutil, "copy", lambda *a: None)

    console = {"links": ["proxy"], "volumes": []}
    hook.after_compose(
        None,
        {
            "DOCKER_ROOTLESS": rootless,
            "ODOO_IMAGES": "/i",
            "HOST_RUN_DIR": "/r",
        },
        {"services": {"console": console}},
        {"tools": SimpleNamespace(sync_folder=lambda *a, **k: None)},
    )

    if rootless == "1":
        assert "links" not in console
        assert console["depends_on"] == {
            "proxy": {"condition": "service_started", "required": True}
        }
    else:
        assert console["links"] == ["proxy"]
        assert "depends_on" not in console
