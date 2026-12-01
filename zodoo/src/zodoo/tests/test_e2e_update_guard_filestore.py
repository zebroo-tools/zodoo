"""Slow end-to-end: a failed, guarded update rewinds database AND filestore.

A probe module installs a few attachments. Its next version ships a
migration that does what a broken migration does to a filestore - it drops
attachments together with their files, adds new ones, commits - and then
fails. The update guard set a restore point and a filestore mark before the
update; `odoo -f pgbackrest restore --target-name <marker>` (the call the
hosting autoupdate makes) must bring both back, so that afterwards every
ir_attachment row has its file and no file is left without a row.
"""

from __future__ import annotations

import re
import textwrap
from pathlib import Path

import pytest

from .conftest import requires_full_stack
from .test_lib_pgbackrest import _retry, _sql

STORE_FNAME = re.compile(r"\b[0-9a-f]{2}/[0-9a-f]{40}\b")
MARKER_LINE = re.compile(r"pgBackRest update safepoint set: (pre_update_\d+)")

MANIFEST = """{
    "name": "Update guard probe",
    "version": "%s",
    "license": "Other proprietary",
    "author": "Zebroo GmbH (hello@zebroo.de)",
    "depends": ["base"],
    "post_init_hook": "post_init_hook",
}
"""

INIT = """
def post_init_hook(env):
    for i in range(20):
        env["ir.attachment"].create(
            {"name": f"guard_probe_{i}", "raw": f"guard probe {i}".encode()}
        )
"""

BROKEN_MIGRATION = """
import os
import uuid

from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    Attachment = env["ir.attachment"]
    probes = Attachment.search([("name", "like", "guard_probe_")], order="id")
    # Drop five attachments the hard way: file and row.
    for att in probes[:5]:
        os.unlink(att._full_path(att.store_fname))
        cr.execute("DELETE FROM ir_attachment WHERE id = %s", (att.id,))
    # Unique content: the filestore is content-addressed, and a file left over
    # from an earlier run would otherwise make the new attachment a no-op.
    for i in range(5):
        Attachment.create(
            {
                "name": f"guard_probe_new_{i}",
                "raw": f"added by 1.1 {i} {uuid.uuid4()}".encode(),
            }
        )
    # A migration that commits half-way is what makes a DB rollback necessary.
    cr.commit()
    raise RuntimeError("guard probe: this update fails on purpose")
"""


def _write_probe(addons: Path, version: str, broken: bool):
    module = addons / "guard_probe"
    module.mkdir(parents=True, exist_ok=True)
    (module / "__manifest__.py").write_text(MANIFEST % version)
    (module / "__init__.py").write_text(textwrap.dedent(INIT))
    migrations = module / "migrations"
    if broken:
        target = migrations / version
        target.mkdir(parents=True, exist_ok=True)
        (target / "post-migrate.py").write_text(
            textwrap.dedent(BROKEN_MIGRATION)
        )
    elif migrations.exists():
        import shutil

        shutil.rmtree(migrations)


def _run_settings(project) -> dict:
    path = Path.home() / ".odoo" / "run" / project.name / "settings"
    values = {}
    for line in path.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def _filestore_dir(project) -> Path:
    settings = _run_settings(project)
    return Path(settings["ODOO_FILES"]) / "filestore" / settings["DBNAME"]


def _files(project) -> set[str]:
    db_dir = _filestore_dir(project)
    return {
        p.relative_to(db_dir).as_posix()
        for p in db_dir.rglob("*")
        if p.is_file()
        and STORE_FNAME.fullmatch(p.relative_to(db_dir).as_posix())
    }


def _compare(project):
    """(missing, orphans): rows without a file, files without a row."""
    out = _sql(
        project,
        "SELECT string_agg(store_fname, ' ') FROM ir_attachment "
        "WHERE store_fname IS NOT NULL",
    )
    assert "(1 row)" in out, out
    rows = set(STORE_FNAME.findall(out))
    files = _files(project)
    return sorted(rows - files), sorted(files - rows)


def _hidden(project) -> list[str]:
    db_dir = _filestore_dir(project)
    return sorted(
        p.name
        for p in db_dir.parent.iterdir()
        if p.name.startswith(f".{db_dir.name}.")
    )


def _down(project):
    """`odoo down` in devmode kills first; a helper container that exits on
    its own meanwhile makes the kill fail. The second call finds nothing left
    to kill and succeeds."""
    if project.run_force("down", check=False, timeout=300).returncode:
        project.run_force("down", timeout=300)


def _postgres_only(project):
    """Start postgres alone and wait until it takes queries. Right after a
    restart it is still recovering and `odoo psql` prints an error instead of
    rows, which would read as an empty ir_attachment."""
    project.run("up", "-d", "postgres", timeout=60 * 10)
    _retry(
        lambda: "db_ready" in _sql(project, "SELECT 'db_ready'", check=False),
        timeout=300,
        interval=5,
        what="postgres to accept queries",
    )


@pytest.mark.slow
@requires_full_stack
def test_e2e_failed_update_rewinds_the_filestore(pgbackrest_project):
    project = pgbackrest_project

    settings = Path.home() / ".odoo" / f"settings.{project.name}"
    with settings.open("a") as fh:
        fh.write("\nPGBR_GUARD_UPDATE=1\n")

    manifest = project.path / "MANIFEST"
    text = manifest.read_text()
    if '"addons_guard"' not in text:
        manifest.write_text(
            text.replace(
                '"addons_tools",', '"addons_tools",\n        "addons_guard",'
            )
        )
    addons = project.path / "addons_guard"
    _write_probe(addons, "19.0.1.0.0", broken=False)
    project.run("reload", timeout=60 * 10)
    project.run("up", "-d", timeout=60 * 10)

    def _backup_ready():
        project.run("pgbackrest", "check", check=False, timeout=120)
        return (
            project.run(
                "pgbackrest",
                "backup",
                "--type",
                "full",
                check=False,
                timeout=600,
            ).returncode
            == 0
        )

    _retry(_backup_ready, timeout=900, interval=15, what="a full backup")

    # 1. A good, guarded update installs the probe and leaves no mark behind.
    first = project.run("update", "guard_probe", timeout=60 * 20)
    assert "Filestore mark set:" in first.stdout
    assert _hidden(project) == []
    probes = _sql(
        project,
        "SELECT count(*) FROM ir_attachment WHERE name LIKE 'guard_probe_%'",
    )
    assert "20" in probes.split()

    # Odoo itself must not write to the filestore while we compare.
    _down(project)
    _postgres_only(project)
    baseline = _compare(project)
    baseline_files = _files(project)
    print(f"baseline missing/orphans: {len(baseline[0])}/{len(baseline[1])}")

    # 2. The broken update: commits half-way, then fails.
    _write_probe(addons, "19.0.1.1.0", broken=True)
    failed = project.run("update", "guard_probe", check=False, timeout=60 * 20)
    assert failed.returncode != 0
    marker = MARKER_LINE.search(failed.stdout).group(1)
    assert "Filestore mark set:" in failed.stdout
    # The migration committed rows and files together, so database and
    # filestore still agree here. The damage shows once the database alone
    # goes back: five rows whose files are gone, five files nobody knows.
    damaged = _files(project)
    print(
        f"after failed update files gone/added: "
        f"{len(baseline_files - damaged)}/{len(damaged - baseline_files)}"
    )
    assert len(baseline_files - damaged) == 5
    assert len(damaged - baseline_files) == 5

    # 3. The hosting autoupdate's rollback call, verbatim.
    project.run("pgbackrest", "switch-wal", check=False, timeout=180)
    restore = project.run_force(
        "pgbackrest", "restore", "--target-name", marker, timeout=900
    )
    assert "Filestore rewound" in restore.stdout
    _retry(
        lambda: "f"
        in _sql(project, "SELECT pg_is_in_recovery()", check=False)
        .lower()
        .split(),
        timeout=300,
        interval=5,
        what="postgres to promote after the restore",
    )
    _down(project)
    _postgres_only(project)

    missing, orphans = _compare(project)
    print(f"after rollback missing/orphans: {len(missing)}/{len(orphans)}")
    assert missing == [] and orphans == baseline[1], (missing, orphans)
    assert _files(project) == baseline_files
    assert _hidden(project) == [
        f".{_filestore_dir(project).name}.failed-{marker}"
    ]

    # 4. The next good update clears the kept, failed filestore.
    _write_probe(addons, "19.0.1.0.0", broken=False)
    project.run("update", "guard_probe", timeout=60 * 20)
    assert _hidden(project) == []
