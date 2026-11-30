"""Filestore marks of the update guard.

The update guard rewinds the database to a named restore point when an update
fails. These tests cover the filestore half: a hardlink mark taken at the
safepoint, swapped back in by a restore to that name, and cleaned up after the
next good update. No Docker needed - everything works on a temporary
directory.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from zodoo import lib_filestore as fs
from zodoo import lib_pgbackrest as pgbr

MARKER = "pre_update_20261130120000"


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


@pytest.fixture
def config(tmp_path):
    files = tmp_path / "files"
    db_dir = files / "filestore" / "db1"
    _write(db_dir / "ab" / ("a" * 40), "kept")
    _write(db_dir / "cd" / ("c" * 40), "deleted by the update")
    (db_dir / "checklist").mkdir()
    return SimpleNamespace(ODOO_FILES=str(files), dbname="db1")


def _db_dir(config):
    return Path(config.ODOO_FILES) / "filestore" / config.dbname


def _simulate_update(db_dir):
    """What a migration does to a filestore: add one file, drop another."""
    _write(db_dir / "ef" / ("e" * 40), "added by the update")
    (db_dir / "cd" / ("c" * 40)).unlink()


def _listing(directory):
    return sorted(
        p.relative_to(directory).as_posix()
        for p in directory.rglob("*")
        if p.is_file()
    )


# --------------------------------------------------------------------------- #
# creating the mark                                                            #
# --------------------------------------------------------------------------- #


def test_mark_is_a_hardlink_copy_next_to_the_filestore(config):
    db_dir = _db_dir(config)
    mark = pgbr.create_update_filestore_mark(config, MARKER)

    assert mark == db_dir.parent / f".db1.mark-{MARKER}"
    assert _listing(mark) == _listing(db_dir)
    original = db_dir / "ab" / ("a" * 40)
    copy = mark / "ab" / ("a" * 40)
    assert copy.stat().st_ino == original.stat().st_ino
    # The GC bookkeeping comes along, empty directories included.
    assert (mark / "checklist").is_dir()


def test_mark_output_names_marker_and_mark(config, capsys):
    mark = pgbr.create_update_filestore_mark(config, MARKER)
    out = capsys.readouterr().out
    assert f"Filestore mark set: {mark}" in out
    assert MARKER in out


def test_mark_failure_warns_and_does_not_raise(config, capsys):
    db_dir = _db_dir(config)
    pool = db_dir.parent / "_common"
    db_dir.rename(pool)
    db_dir.symlink_to(pool)

    assert pgbr.create_update_filestore_mark(config, MARKER) is None
    out = capsys.readouterr().out
    assert "DATABASE ONLY" in out
    assert not fs.mark_path(db_dir, MARKER).exists()


def test_mark_without_filestore_warns(tmp_path, capsys):
    config = SimpleNamespace(ODOO_FILES=str(tmp_path), dbname="nothing")
    assert pgbr.create_update_filestore_mark(config, MARKER) is None
    assert "DATABASE ONLY" in capsys.readouterr().out


def test_interrupted_copy_leaves_no_mark(config, monkeypatch):
    db_dir = _db_dir(config)

    def boom(src, dst):
        raise OSError("link count exhausted")

    monkeypatch.setattr(fs.os, "link", boom)
    with pytest.raises(OSError):
        fs.create_mark(db_dir, MARKER)
    leftovers = [p.name for p in db_dir.parent.iterdir() if p.name != "db1"]
    assert leftovers == []


# --------------------------------------------------------------------------- #
# rollback                                                                     #
# --------------------------------------------------------------------------- #


def test_rollback_swaps_the_mark_back_in(config, capsys):
    db_dir = _db_dir(config)
    before = _listing(db_dir)
    pgbr.create_update_filestore_mark(config, MARKER)
    _simulate_update(db_dir)
    after_update = _listing(db_dir)

    assert pgbr._rewind_filestore(config, MARKER) is True

    assert _listing(db_dir) == before
    failed = db_dir.parent / f".db1.failed-{MARKER}"
    assert _listing(failed) == after_update
    assert not fs.mark_path(db_dir, MARKER).exists()
    assert "Filestore rewound" in capsys.readouterr().out


def test_rollback_without_mark_warns_and_touches_nothing(config, capsys):
    db_dir = _db_dir(config)
    _simulate_update(db_dir)
    after_update = _listing(db_dir)

    assert pgbr._rewind_filestore(config, MARKER) is False

    assert _listing(db_dir) == after_update
    out = capsys.readouterr().out
    assert "FILESTORE NOT REWOUND" in out
    assert "Only the database went back" in out


def test_rollback_replaces_an_older_failed_copy(config):
    db_dir = _db_dir(config)
    _write(fs.failed_path(db_dir, MARKER) / "stale", "x")
    pgbr.create_update_filestore_mark(config, MARKER)
    _simulate_update(db_dir)

    assert pgbr._rewind_filestore(config, MARKER) is True
    assert not (fs.failed_path(db_dir, MARKER) / "stale").exists()


def test_restore_by_target_name_rewinds_the_filestore(config, monkeypatch):
    """The path zCloud's autoupdate takes: `odoo -f pgbackrest restore
    --target-name <marker>` ends up in _perform_restore with force set."""
    db_dir = _db_dir(config)
    before = _listing(db_dir)
    pgbr.create_update_filestore_mark(config, MARKER)
    _simulate_update(db_dir)

    calls = []
    monkeypatch.setattr(
        pgbr.Commands, "invoke", lambda *a, **kw: calls.append(a[1])
    )
    monkeypatch.setattr(pgbr, "__dc", lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(pgbr, "_pgbr_oneoff", lambda *a, **kw: None)
    monkeypatch.setattr(pgbr, "_wait_until_promoted", lambda *a, **kw: True)
    config.force = True

    pgbr._perform_restore(None, config, None, None, MARKER)

    assert _listing(db_dir) == before
    assert calls[0] == "down"


def test_restore_by_target_time_leaves_the_filestore_alone(
    config, monkeypatch
):
    db_dir = _db_dir(config)
    pgbr.create_update_filestore_mark(config, MARKER)
    _simulate_update(db_dir)
    after_update = _listing(db_dir)

    monkeypatch.setattr(pgbr.Commands, "invoke", lambda *a, **kw: None)
    monkeypatch.setattr(pgbr, "__dc", lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(pgbr, "_pgbr_oneoff", lambda *a, **kw: None)
    monkeypatch.setattr(pgbr, "_wait_until_promoted", lambda *a, **kw: True)
    config.force = True

    pgbr._perform_restore(None, config, None, "2026-11-30 12:00:00", None)

    assert _listing(db_dir) == after_update
    assert fs.mark_path(db_dir, MARKER).is_dir()


def test_failed_database_restore_leaves_the_filestore_alone(
    config, monkeypatch
):
    import subprocess

    db_dir = _db_dir(config)
    pgbr.create_update_filestore_mark(config, MARKER)
    _simulate_update(db_dir)
    after_update = _listing(db_dir)

    def fail(*a, **kw):
        raise subprocess.CalledProcessError(1, "pgbackrest")

    monkeypatch.setattr(pgbr.Commands, "invoke", lambda *a, **kw: None)
    monkeypatch.setattr(pgbr, "__dc", lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(pgbr, "_pgbr_oneoff", fail)
    config.force = True

    with pytest.raises(SystemExit):
        pgbr._perform_restore(None, config, None, None, MARKER)

    assert _listing(db_dir) == after_update
    assert fs.mark_path(db_dir, MARKER).is_dir()


# --------------------------------------------------------------------------- #
# lifetime                                                                     #
# --------------------------------------------------------------------------- #


def test_good_update_drops_mark_and_failed_copies(config):
    db_dir = _db_dir(config)
    # A previous update failed and was rolled back ...
    pgbr.create_update_filestore_mark(config, MARKER)
    _simulate_update(db_dir)
    pgbr._rewind_filestore(config, MARKER)
    assert fs.failed_path(db_dir, MARKER).is_dir()
    # ... the next one sets its own mark and succeeds.
    second = "pre_update_20261201120000"
    pgbr.create_update_filestore_mark(config, second)

    pgbr.discard_update_filestore_marks(config)

    hidden = [p.name for p in db_dir.parent.iterdir() if p.name != "db1"]
    assert hidden == []
    # The live filestore is untouched; dropping the mark only dropped links.
    assert (db_dir / "ab" / ("a" * 40)).read_text() == "kept"


def test_cleanup_leaves_other_databases_and_foreign_dirs_alone(config):
    db_dir = _db_dir(config)
    other = db_dir.parent / "db2"
    _write(other / "ab" / ("b" * 40), "other")
    other_mark = fs.create_mark(other, MARKER)
    unshare_staging = db_dir.parent / ".db1.zodoo-unshare"
    unshare_staging.mkdir()
    pgbr.create_update_filestore_mark(config, MARKER)

    pgbr.discard_update_filestore_marks(config)

    assert other_mark.is_dir()
    assert unshare_staging.is_dir()
    assert not fs.mark_path(db_dir, MARKER).exists()


def test_cleanup_failure_does_not_raise(config, monkeypatch, capsys):
    pgbr.create_update_filestore_mark(config, MARKER)

    def boom(path):
        raise PermissionError("denied")

    monkeypatch.setattr(fs.shutil, "rmtree", boom)
    pgbr.discard_update_filestore_marks(config)
    assert "Could not remove old filestore marks" in capsys.readouterr().out


def test_dedup_skips_marks(config, capsys):
    """`filestore dedup` treats visible directories as databases; a mark must
    not be pooled as if it were one."""
    db_dir = _db_dir(config)
    mark = pgbr.create_update_filestore_mark(config, MARKER)
    capsys.readouterr()

    fs.dedup.callback.__wrapped__(config)

    out = capsys.readouterr().out
    assert "db1:" in out
    assert mark.name not in out
    assert not (db_dir.parent / "_common" / mark.name).exists()
