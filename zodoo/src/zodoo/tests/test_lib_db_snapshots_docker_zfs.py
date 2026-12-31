"""Tests for the online mode of zodoo.lib_db_snapshots_docker_zfs.

No ZFS and no docker here: every external command is recorded in one list,
so the tests assert on the order of the commands - that is what decides
whether postgres keeps running and whether the snapshot is atomic.
"""

from __future__ import annotations

import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest

from zodoo import lib_db_snapshots_docker_zfs as mod

PG = "tank/docker/proj_odoo_postgres_volume"
FS = "tank/docker/proj_filestore_db1"


@pytest.fixture
def calls(monkeypatch):
    """Record docker compose and root commands instead of running them."""
    log = []

    def dc(config, cmd):
        log.append(("dc", list(cmd)))

    def dc_out(config, cmd):
        log.append(("dc_out", list(cmd)))
        return ""

    def check_call(cmd, **kwargs):
        log.append(("sh", [str(x) for x in cmd]))
        return 0

    monkeypatch.setattr(mod, "__dc", dc)
    monkeypatch.setattr(mod, "__dc_out", dc_out)
    monkeypatch.setattr(mod, "root_cmd", lambda *cmd: [str(x) for x in cmd])
    monkeypatch.setattr(mod, "search_env_path", lambda name: name)
    monkeypatch.setattr(mod, "zfs", "zfs")
    monkeypatch.setattr(mod.subprocess, "check_call", check_call)
    return log


def _config(**kwargs):
    values = dict(
        force=True,
        run_pgbackrest=False,
        ODOO_FILES_COMMON=False,
        ODOO_FILES="/srv/files",
        dbname="db1",
        project_name="proj",
    )
    values.update(kwargs)
    return SimpleNamespace(**values)


def _index(log, predicate):
    hits = [i for i, entry in enumerate(log) if predicate(entry)]
    assert hits, f"command not found in {log}"
    return hits[0]


def _is_checkpoint(entry):
    return entry[0] == "dc" and "CHECKPOINT" in entry[1]


def _is_snapshot(entry):
    return entry[0] == "sh" and entry[1][:2] == ["zfs", "snapshot"]


# --------------------------------------------------------------------------- #
# save                                                                         #
# --------------------------------------------------------------------------- #


@pytest.fixture
def existing_datasets(monkeypatch):
    """Both datasets exist already, no snapshot of the name yet."""
    monkeypatch.setattr(
        mod,
        "_snapshot_datasets",
        lambda config: [
            (PG, Path("/pg")),
            (FS, Path("/srv/files/filestore/db1")),
        ],
    )
    monkeypatch.setattr(mod, "_get_zfs_path", lambda config: PG)
    monkeypatch.setattr(mod, "__is_zfs_fs", lambda path: "@" not in str(path))


def test_save_online_does_not_stop_postgres(calls, existing_datasets):
    mod.make_snapshot(None, _config(), "s1")

    assert not [c for c in calls if c[0] == "dc" and c[1][0] in ("stop", "rm")]
    checkpoint = _index(calls, _is_checkpoint)
    snapshot = _index(calls, _is_snapshot)
    assert checkpoint < snapshot
    # one call with both datasets: zfs takes them atomically
    assert [c for c in calls if _is_snapshot(c)] == [
        ("sh", ["zfs", "snapshot", f"{PG}@s1", f"{FS}@s1"])
    ]


def test_save_with_stop_keeps_the_previous_behaviour(calls, existing_datasets):
    mod.make_snapshot(None, _config(), "s1", stop=True)

    assert calls[0] == ("dc", ["stop", "-t", "0", "postgres"])
    assert not [c for c in calls if _is_checkpoint(c)]
    assert _index(calls, _is_snapshot) < len(calls) - 1
    assert calls[-1] == ("dc", ["up", "-d", "postgres"])


def test_first_save_turns_missing_datasets_into_datasets(
    calls, existing_datasets, monkeypatch
):
    monkeypatch.setattr(mod, "__is_zfs_fs", lambda path: str(path) == PG)
    monkeypatch.setattr(mod, "_filestore_services", lambda config: ["odoo"])
    converted = []
    monkeypatch.setattr(
        mod,
        "_turn_into_dataset",
        lambda path, dataset: converted.append(dataset),
    )

    mod.make_snapshot(None, _config(), "s1")

    assert converted == [FS]
    assert calls[0] == ("dc", ["stop", "odoo"])
    # postgres was not stopped, so it still gets its checkpoint
    assert _index(calls, _is_checkpoint) < _index(calls, _is_snapshot)
    assert calls[-1] == ("dc", ["up", "-d", "odoo"])


def test_zfs_snapshot_groups_by_pool(calls):
    mod._zfs_snapshot([f"{PG}@a", f"{FS}@a", "other/x@a"])

    assert [c[1] for c in calls if _is_snapshot(c)] == [
        ["zfs", "snapshot", f"{PG}@a", f"{FS}@a"],
        ["zfs", "snapshot", "other/x@a"],
    ]


# --------------------------------------------------------------------------- #
# restore                                                                      #
# --------------------------------------------------------------------------- #


@pytest.fixture
def restorable(calls, monkeypatch):
    monkeypatch.setattr(mod, "_get_zfs_path", lambda config: PG)
    monkeypatch.setattr(mod, "_get_path", lambda config: Path("/pg"))
    monkeypatch.setattr(
        mod, "_find_snapshot", lambda dataset, name: f"{dataset}@{name}"
    )
    monkeypatch.setattr(
        mod, "_postgres_services", lambda config: ["postgres", "pgbackrest"]
    )
    monkeypatch.setattr(mod, "_filestore_services", lambda config: ["odoo"])
    monkeypatch.setattr(mod, "_filestore_skip_reason", lambda config: None)
    monkeypatch.setattr(mod, "_filestore_zfs_path", lambda config: FS)
    monkeypatch.setattr(mod, "_filestore_path", lambda config: Path("/fs"))
    monkeypatch.setattr(mod, "__is_zfs_fs", lambda path: True)
    monkeypatch.setattr(
        mod,
        "_rollback_dataset",
        lambda dataset, mountpoint, snapshot: calls.append(
            ("rollback", [dataset, snapshot])
        ),
    )
    monkeypatch.setattr(
        mod,
        "_prepare_timeline_switch",
        lambda config: calls.append(("prepare", [])),
    )
    monkeypatch.setattr(
        mod,
        "_finish_timeline_switch",
        lambda config: calls.append(("finish", [])),
    )
    return calls


def test_restore_with_pgbackrest_switches_timeline(restorable):
    mod.restore(None, _config(run_pgbackrest=True), "s1")

    services = ["postgres", "pgbackrest", "odoo"]
    assert restorable == [
        ("dc", ["stop", "-t", "0"] + services),
        ("dc", ["rm", "-f"] + services),
        ("rollback", [PG, f"{PG}@s1"]),
        ("rollback", [FS, f"{FS}@s1"]),
        ("prepare", []),
        ("dc", ["up", "-d"] + services),
        ("finish", []),
    ]


def test_restore_without_pgbackrest_has_no_timeline_step(restorable):
    mod.restore(None, _config(run_pgbackrest=False), "s1")

    kinds = [c[0] for c in restorable]
    assert "prepare" not in kinds and "finish" not in kinds
    assert restorable[-1] == (
        "dc",
        ["up", "-d", "postgres", "pgbackrest", "odoo"],
    )


def test_restore_skipped_filestore_swaps_postgres_only(
    restorable, monkeypatch
):
    monkeypatch.setattr(
        mod, "_filestore_skip_reason", lambda config: "symlink"
    )

    mod.restore(None, _config(), "s1")

    assert [c for c in restorable if c[0] == "rollback"] == [
        ("rollback", [PG, f"{PG}@s1"])
    ]
    assert restorable[0] == (
        "dc",
        ["stop", "-t", "0", "postgres", "pgbackrest"],
    )


def test_rollback_dataset_keeps_old_dataset_and_clones(calls, monkeypatch):
    monkeypatch.setattr(mod, "__is_zfs_fs", lambda path: str(path) == PG)

    mod._rollback_dataset(PG, Path("/pg"), f"{PG}.0@s1")

    commands = [c[1] for c in calls if c[0] == "sh"]
    assert ["zfs", "rename", PG, f"{PG}.0"] in commands
    assert ["zfs", "set", "canmount=noauto", f"{PG}.0"] in commands
    assert commands[-1] == [
        "zfs",
        "clone",
        "-o",
        "mountpoint=/pg",
        f"{PG}.0@s1",
        PG,
    ]
    assert commands.index(["zfs", "rename", PG, f"{PG}.0"]) < len(commands) - 1


def test_rollback_dataset_follows_snapshot_into_renamed_dataset(calls, monkeypatch):
    # zfs rename moves the snapshots along: PG@s1 is PG.0@s1 afterwards.
    monkeypatch.setattr(mod, "__is_zfs_fs", lambda path: str(path) == PG)

    mod._rollback_dataset(PG, Path("/pg"), f"{PG}@s1")

    commands = [c[1] for c in calls if c[0] == "sh"]
    assert commands[-1] == ["zfs", "clone", "-o", "mountpoint=/pg", f"{PG}.0@s1", PG]


def test_recovery_settings_replace_old_entries():
    old = (
        "shared_buffers = '1GB'\n"
        "restore_command = 'old'\n"
        "recovery_target_time = '2020-01-01'\n"
        f"{mod.RECOVERY_MARK}\n"
    )

    lines = mod.recovery_settings(old, "main").splitlines()

    assert lines[0] == "shared_buffers = '1GB'"
    assert lines.count(mod.RECOVERY_MARK) == 1
    assert "restore_command = 'old'" not in lines
    assert not [x for x in lines if x.startswith("recovery_target_time")]
    restore = [x for x in lines if x.startswith("restore_command")]
    assert len(restore) == 1
    # only timeline history files come from the archive, WAL never
    assert "*.history) pgbackrest --stanza=main archive-get" in restore[0]
    assert "*) exit 1" in restore[0]
    assert "recovery_target_action = 'promote'" in lines


# --------------------------------------------------------------------------- #
# filestore detection                                                          #
# --------------------------------------------------------------------------- #


@pytest.fixture
def files_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "_filestore_dir", lambda config: tmp_path)
    monkeypatch.setattr(mod, "_zfs_dataset_of", lambda path: "tank/files")
    return tmp_path


def test_filestore_on_zfs_is_included(files_dir):
    (files_dir / "db1").mkdir()

    assert mod._filestore_skip_reason(_config()) is None
    assert (
        mod._filestore_zfs_path(_config()) == "tank/files/proj_filestore_db1"
    )


def test_filestore_symlink_to_common_is_skipped(files_dir):
    (files_dir / mod.COMMON_DIR_NAME).mkdir()
    (files_dir / "db1").symlink_to(files_dir / mod.COMMON_DIR_NAME)

    reason = mod._filestore_skip_reason(_config())

    assert reason and mod.COMMON_DIR_NAME in reason and "symlink" in reason


def test_filestore_hardlink_pool_is_skipped(files_dir):
    (files_dir / "db1").mkdir()

    assert "ODOO_FILES_COMMON" in mod._filestore_skip_reason(
        _config(ODOO_FILES_COMMON=True)
    )


def test_filestore_missing_or_not_on_zfs_is_skipped(files_dir, monkeypatch):
    assert "does not exist" in mod._filestore_skip_reason(_config())

    (files_dir / "db1").mkdir()
    monkeypatch.setattr(mod, "_zfs_dataset_of", lambda path: None)
    assert "not on ZFS" in mod._filestore_skip_reason(_config())


def test_snapshot_datasets_prints_hint_for_skipped_filestore(
    files_dir, monkeypatch, capsys
):
    monkeypatch.setattr(mod, "_get_zfs_path", lambda config: PG)
    monkeypatch.setattr(mod, "_get_path", lambda config: Path("/pg"))
    (files_dir / mod.COMMON_DIR_NAME).mkdir()
    (files_dir / "db1").symlink_to(files_dir / mod.COMMON_DIR_NAME)

    datasets = mod._snapshot_datasets(_config())

    assert datasets == [(PG, Path("/pg"))]
    assert "Filestore not included" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# services                                                                     #
# --------------------------------------------------------------------------- #


def test_services_mounting_only_running_services_with_the_source(
    tmp_path, monkeypatch
):
    compose = tmp_path / "docker-compose.yml"
    compose.write_text(
        "services:\n"
        "  postgres:\n"
        "    volumes: ['odoo_postgres_volume:/var/lib/postgresql/data']\n"
        "  pgbackrest:\n"
        "    volumes:\n"
        "      - type: volume\n"
        "        source: odoo_postgres_volume\n"
        "        target: /var/lib/postgresql/data\n"
        "  odoo:\n"
        "    volumes: ['/srv/files:/opt/files:rprivate']\n"
        "  stopped:\n"
        "    volumes: ['odoo_postgres_volume:/data']\n"
    )
    monkeypatch.setattr(
        mod, "__dc_out", lambda config, cmd: "postgres\npgbackrest\nodoo\n"
    )
    config = _config(files={"docker_compose": compose})

    assert mod._postgres_services(config) == ["postgres", "pgbackrest"]
    assert mod._filestore_services(config) == ["odoo"]


# --------------------------------------------------------------------------- #
# command                                                                      #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("stop", [False, True])
def test_save_command_passes_stop_to_the_zfs_manager(stop):
    from zodoo import lib_db_snapshots

    seen = {}

    def make_snapshot(ctx, config, name, stop=False):
        seen.update(name=name, stop=stop)
        return name

    manager = SimpleNamespace(
        SUPPORTS_ONLINE=True,
        assert_environment=lambda config: None,
        make_snapshot=make_snapshot,
    )
    command = inspect.unwrap(lib_db_snapshots.snapshot_make.callback)

    command(None, SimpleNamespace(snapshot_manager=manager), "s1", stop)

    assert seen == {"name": "s1", "stop": stop}


def test_save_command_keeps_old_signature_for_other_managers():
    from zodoo import lib_db_snapshots

    seen = []
    manager = SimpleNamespace(
        assert_environment=lambda config: None,
        make_snapshot=lambda ctx, config, name: seen.append(name) or name,
    )
    command = inspect.unwrap(lib_db_snapshots.snapshot_make.callback)

    command(None, SimpleNamespace(snapshot_manager=manager), "s1", False)

    assert seen == ["s1"]


def test_zfs_parent_lookup_runs_findmnt_as_root(monkeypatch):
    # /var/lib/docker is 710 root on a stock Docker install: findmnt as the
    # project user cannot stat volumes/ and the save aborted with NotZFS.
    seen = []

    def check_output(cmd, **kwargs):
        seen.append(list(cmd))
        return "tank/docker zfs\n"

    monkeypatch.setattr(mod, "root_cmd", lambda *cmd: ["SUDO"] + list(cmd))
    monkeypatch.setattr(mod.subprocess, "check_output", check_output)
    assert mod._get_zfs_pool_or_zfs_parent("/var/lib/docker/volumes") == "tank/docker"
    assert seen[0][:2] == ["SUDO", "findmnt"]


@pytest.mark.parametrize("output", ["", "/dev/sda2 ext4\n"])
def test_zfs_parent_lookup_raises_not_zfs_off_zfs(monkeypatch, output):
    monkeypatch.setattr(mod, "root_cmd", lambda *cmd: list(cmd))
    monkeypatch.setattr(mod.subprocess, "check_output", lambda cmd, **kw: output)
    with pytest.raises(mod.NotZFS):
        mod._get_zfs_pool_or_zfs_parent("/var/lib/docker/volumes")


def test_failed_first_save_starts_the_stopped_services_again(
    calls, existing_datasets, monkeypatch
):
    monkeypatch.setattr(mod, "__is_zfs_fs", lambda path: str(path) == FS)
    monkeypatch.setattr(mod, "_postgres_services", lambda config: ["postgres"])

    def fail(config):
        raise PermissionError("/var/lib/docker/volumes/x")

    monkeypatch.setattr(mod, "_turn_into_subvolume", fail)

    with pytest.raises(PermissionError):
        mod.make_snapshot(None, _config(), "s1")

    assert calls[0] == ("dc", ["stop", "postgres"])
    assert calls[-1] == ("dc", ["up", "-d", "postgres"])
    assert not [c for c in calls if _is_snapshot(c)]


def test_path_exists_checks_as_root(monkeypatch):
    seen = []

    def call(cmd, **kwargs):
        seen.append(list(cmd))
        return 0

    monkeypatch.setattr(mod, "root_cmd", lambda *cmd: ["SUDO"] + [str(x) for x in cmd])
    monkeypatch.setattr(mod.subprocess, "call", call)
    assert mod._path_exists("/var/lib/docker/volumes/x")
    assert seen == [["SUDO", "test", "-e", "/var/lib/docker/volumes/x"]]
