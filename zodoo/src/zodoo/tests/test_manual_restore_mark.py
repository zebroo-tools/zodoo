"""Marks set by hand: `odoo pgbackrest mark` / `marks`.

A mark is the update guard's safety net on demand - a named restore point
plus a filestore mark, recorded in an index so it can be listed and rewound
to later. Postgres and Docker are stubbed; the filestore half works on a
temporary directory.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import click
import pytest

from zodoo import lib_control_with_docker as ctl
from zodoo import lib_filestore as fs
from zodoo import lib_pgbackrest as pgbr

BACKUP = "20261201-020000F"


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def _listing(directory):
    return sorted(
        p.relative_to(directory).as_posix()
        for p in directory.rglob("*")
        if p.is_file()
    )


@pytest.fixture
def config(tmp_path):
    files = tmp_path / "files"
    _write(files / "filestore" / "db1" / "ab" / ("a" * 40), "before")
    return SimpleNamespace(
        ODOO_FILES=str(files),
        dbname="db1",
        HOST_RUN_DIR=str(tmp_path / "run"),
        run_pgbackrest=True,
        run_postgres=True,
        force=True,
    )


@pytest.fixture
def machine(monkeypatch):
    """Stub everything that would talk to postgres or docker, and record it."""
    calls = []
    monkeypatch.setattr(
        pgbr, "_list_backups", lambda config: [("full", BACKUP)]
    )
    monkeypatch.setattr(
        pgbr,
        "_create_restore_point",
        lambda config, marker: calls.append(("restore_point", marker)),
    )
    monkeypatch.setattr(
        ctl,
        "stop_update_blocking_roles",
        lambda config: calls.append(("stop",)),
    )
    monkeypatch.setattr(
        ctl,
        "start_update_blocking_roles",
        lambda config: calls.append(("start",)),
    )
    return calls


def _db_dir(config):
    return Path(config.ODOO_FILES) / "filestore" / config.dbname


def _raw(command):
    return inspect.unwrap(command.callback)


# --------------------------------------------------------------------------- #
# setting a mark                                                               #
# --------------------------------------------------------------------------- #


def test_mark_sets_restore_point_and_filestore_mark_with_writers_down(
    config, machine
):
    mark = pgbr.create_manual_mark(config, "before_import")

    assert machine == [
        ("stop",),
        ("restore_point", "before_import"),
        ("start",),
    ]
    assert fs.find_mark(_db_dir(config), "before_import")
    assert mark["name"] == "before_import"
    assert mark["backup_label"] == BACKUP
    assert mark["filestore"] is True
    assert pgbr.read_marks(config) == [mark]


def test_writers_come_back_when_the_restore_point_fails(
    config, machine, monkeypatch
):
    def boom(config, marker):
        raise RuntimeError("postgres down")

    monkeypatch.setattr(pgbr, "_create_restore_point", boom)
    with pytest.raises(SystemExit):
        pgbr.create_manual_mark(config, "x")

    assert machine[-1] == ("start",)
    assert pgbr.read_marks(config) == []
    assert not fs.find_mark(_db_dir(config), "x")


@pytest.mark.parametrize(
    "name",
    ["", "has space", "semi;colon", "ä", "x" * 64, "../up"],
)
def test_invalid_names_are_refused_before_anything_stops(
    config, machine, name
):
    with pytest.raises(SystemExit):
        pgbr.create_manual_mark(config, name)
    assert machine == []


def test_update_guard_prefix_is_reserved(config, machine):
    with pytest.raises(SystemExit):
        pgbr.create_manual_mark(config, pgbr.UPDATE_MARK_PREFIX + "1")
    assert machine == []


def test_duplicate_name_is_refused(config, machine):
    pgbr.create_manual_mark(config, "one")
    machine.clear()
    with pytest.raises(SystemExit):
        pgbr.create_manual_mark(config, "one")
    assert machine == []


def test_without_a_backup_there_is_no_mark(config, machine, monkeypatch):
    monkeypatch.setattr(pgbr, "_list_backups", lambda config: [])
    with pytest.raises(SystemExit):
        pgbr.create_manual_mark(config, "one")
    assert machine == []


def test_missing_filestore_marks_database_only(config, machine, capsys):
    config.ODOO_FILES = ""  # e.g. the filestore lives in a named volume
    mark = pgbr.create_manual_mark(config, "db_only")
    assert mark["filestore"] is False
    assert "DATABASE ONLY" in capsys.readouterr().out


def test_mark_command_prints_the_line_zcloud_reads(config, machine, capsys):
    _raw(pgbr.pgbackrest_mark)(config, "release_1")
    assert "pgBackRest mark set: release_1" in capsys.readouterr().out


def test_mark_command_without_name_picks_a_timestamp(config, machine):
    _raw(pgbr.pgbackrest_mark)(config, None)
    (mark,) = pgbr.read_marks(config)
    assert mark["name"].startswith("mark_")
    assert pgbr.MARK_NAME.match(mark["name"])


def test_marks_json_lists_oldest_first(config, machine, capsys):
    pgbr.create_manual_mark(config, "one")
    pgbr.create_manual_mark(config, "two")
    capsys.readouterr()

    _raw(pgbr.pgbackrest_marks)(config, True)

    data = json.loads(capsys.readouterr().out)
    assert [m["name"] for m in data] == ["one", "two"]
    assert set(data[0]) == {"name", "created", "backup_label", "filestore"}


def test_marks_without_index_is_empty(config, capsys):
    _raw(pgbr.pgbackrest_marks)(config, True)
    assert json.loads(capsys.readouterr().out) == []


# --------------------------------------------------------------------------- #
# the update guard leaves them alone                                           #
# --------------------------------------------------------------------------- #


def test_good_update_keeps_manual_marks(config, machine):
    pgbr.create_manual_mark(config, "manual")
    pgbr.create_update_filestore_mark(config, "pre_update_20261201")

    pgbr.discard_update_filestore_marks(config)

    db_dir = _db_dir(config)
    assert fs.find_mark(db_dir, "manual")
    assert not fs.find_mark(db_dir, "pre_update_20261201")


# --------------------------------------------------------------------------- #
# jumping back                                                                 #
# --------------------------------------------------------------------------- #


@pytest.fixture
def restore(monkeypatch):
    """Stub the database half of a restore; record the backup it started from."""
    seen = {}

    def perform(ctx, config, backup_label, target_time, target_name, *a):
        seen["backup_label"] = backup_label

    monkeypatch.setattr(pgbr, "_perform_restore", perform)
    return seen


def test_restore_starts_from_the_backup_recorded_with_the_mark(
    config, machine, restore, monkeypatch
):
    pgbr.create_manual_mark(config, "old")
    # Another backup ran since - pgbackrest would pick that one by default.
    monkeypatch.setattr(
        pgbr,
        "_list_backups",
        lambda config: [("incr", "newer"), ("full", BACKUP)],
    )
    _raw(pgbr.pgbackrest_restore)(
        None, config, None, None, "old", False, False
    )
    assert restore["backup_label"] == BACKUP


def test_explicit_backup_label_wins(config, machine, restore):
    pgbr.create_manual_mark(config, "old")
    _raw(pgbr.pgbackrest_restore)(
        None, config, "chosen", None, "old", False, False
    )
    assert restore["backup_label"] == "chosen"


@pytest.fixture
def database_restore(monkeypatch):
    monkeypatch.setattr(pgbr.Commands, "invoke", lambda *a, **kw: None)
    monkeypatch.setattr(pgbr, "__dc", lambda *a, **kw: None)
    monkeypatch.setattr(pgbr, "_pgbr_oneoff", lambda *a, **kw: None)
    monkeypatch.setattr(pgbr, "_wait_until_promoted", lambda *a, **kw: True)


def test_jump_back_rewinds_filestore_and_keeps_the_mark(
    config, machine, database_restore
):
    db_dir = _db_dir(config)
    before = _listing(db_dir)
    pgbr.create_manual_mark(config, "one")
    _write(db_dir / "ef" / ("e" * 40), "after the mark")

    pgbr._perform_restore(None, config, None, None, "one")

    assert _listing(db_dir) == before
    # Renewed, so the same mark can be jumped back to again.
    assert fs.find_mark(db_dir, "one")
    assert [m["name"] for m in pgbr.read_marks(config)] == ["one"]


def test_jump_back_twice_to_the_same_mark(config, machine, database_restore):
    db_dir = _db_dir(config)
    before = _listing(db_dir)
    pgbr.create_manual_mark(config, "one")

    _write(db_dir / "ef" / ("e" * 40), "first try")
    pgbr._perform_restore(None, config, None, None, "one")
    _write(db_dir / "12" / ("1" * 40), "second try")
    pgbr._perform_restore(None, config, None, None, "one")

    assert _listing(db_dir) == before


def test_marks_after_the_target_are_dropped(
    config, machine, database_restore, capsys
):
    db_dir = _db_dir(config)
    pgbr.create_manual_mark(config, "one")
    pgbr.create_manual_mark(config, "two")
    pgbr.create_manual_mark(config, "three")

    pgbr._perform_restore(None, config, None, None, "one")

    assert [m["name"] for m in pgbr.read_marks(config)] == ["one"]
    assert not fs.find_mark(db_dir, "two")
    assert not fs.find_mark(db_dir, "three")
    out = capsys.readouterr().out
    assert "Mark 'two'" in out and "Mark 'three'" in out


def test_restore_to_an_update_marker_leaves_manual_marks_alone(
    config, machine, database_restore
):
    pgbr.create_manual_mark(config, "manual")
    pgbr.create_update_filestore_mark(config, "pre_update_20261201")

    pgbr._perform_restore(None, config, None, None, "pre_update_20261201")

    assert [m["name"] for m in pgbr.read_marks(config)] == ["manual"]


def test_index_needs_a_run_dir(config):
    del config.HOST_RUN_DIR
    assert pgbr.read_marks(config) == []
    with pytest.raises(click.ClickException):
        pgbr._write_marks(config, [])
