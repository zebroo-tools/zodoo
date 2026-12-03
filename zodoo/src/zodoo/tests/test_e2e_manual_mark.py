"""Slow end-to-end: `odoo pgbackrest mark` and the jump back to it.

The probe module of the update guard test installs a few attachments. Then a
mark is set, a newer backup runs, and the module's next version drops five
attachments with their files and adds five new ones - a normal, successful
change. `odoo -f pgbackrest restore --target-name <mark>` must bring database
and filestore back to the mark: every ir_attachment row has its file and no
file is left without a row.
"""

from __future__ import annotations

import json
import re
import textwrap

import pytest

from .conftest import requires_full_stack
from .test_e2e_update_guard_filestore import (
    BROKEN_MIGRATION,
    _compare,
    _down,
    _files,
    _filestore_dir,
    _hidden,
    _postgres_only,
    _write_probe,
)
from .test_lib_pgbackrest import _retry, _sql

MARK = "e2e_mark"
LATER = "e2e_later"
# The guard test's migration minus the failure at its end.
CHANGE_MIGRATION = BROKEN_MIGRATION.replace(
    '    raise RuntimeError("guard probe: this update fails on purpose")\n', ""
)


def _probe_counts(project):
    """(original probes, probes the change added)."""
    out = _sql(
        project,
        "SELECT 'n=' || count(*) FILTER (WHERE name NOT LIKE 'guard_probe_new%')"
        " || '/' || count(*) FILTER (WHERE name LIKE 'guard_probe_new%')"
        " FROM ir_attachment WHERE name LIKE 'guard_probe%'",
    )
    old, new = re.search(r"n=(\d+)/(\d+)", out).groups()
    return int(old), int(new)


def _marks(project):
    out = project.run("pgbackrest", "marks", "--json", timeout=120).stdout
    line = next(ln for ln in out.splitlines() if ln.startswith("["))
    return [m["name"] for m in json.loads(line)]


def _full_backup(project):
    def ready():
        project.run("pgbackrest", "check", check=False, timeout=120)
        return (
            project.run(
                "pgbackrest", "backup", "--type", "full", check=False, timeout=600
            ).returncode
            == 0
        )

    _retry(ready, timeout=900, interval=15, what="a full backup")


@pytest.mark.slow
@requires_full_stack
def test_e2e_jump_back_to_a_manual_mark(pgbackrest_project):
    project = pgbackrest_project

    manifest = project.path / "MANIFEST"
    text = manifest.read_text()
    if '"addons_guard"' not in text:
        manifest.write_text(
            text.replace('"addons_tools",', '"addons_tools",\n        "addons_guard",')
        )
    addons = project.path / "addons_guard"
    _write_probe(addons, "19.0.1.0.0", broken=False)
    project.run("reload", timeout=60 * 10)
    project.run("up", "-d", timeout=60 * 10)
    project.run("update", "guard_probe", timeout=60 * 20)
    _full_backup(project)

    # 1. Mark. Odoo is up; mark stops and restarts the writers itself.
    marked = project.run("pgbackrest", "mark", MARK, timeout=600)
    assert f"pgBackRest mark set: {MARK}" in marked.stdout
    assert "DATABASE ONLY" not in marked.stdout
    _down(project)
    _postgres_only(project)
    baseline = _compare(project)
    baseline_files = _files(project)
    print(f"baseline missing/orphans: {len(baseline[0])}/{len(baseline[1])}")

    # 2. A newer backup - a restore that started from it could never reach
    # the mark - and a change to data and attachments that succeeds.
    project.run("up", "-d", timeout=60 * 10)
    _full_backup(project)
    module = addons / "guard_probe"
    (module / "__manifest__.py").write_text(
        (module / "__manifest__.py").read_text().replace("19.0.1.0.0", "19.0.1.1.0")
    )
    target = module / "migrations" / "19.0.1.1.0"
    target.mkdir(parents=True, exist_ok=True)
    (target / "post-migrate.py").write_text(textwrap.dedent(CHANGE_MIGRATION))
    project.run("update", "guard_probe", timeout=60 * 20)
    later = project.run("pgbackrest", "mark", LATER, timeout=600)
    assert f"pgBackRest mark set: {LATER}" in later.stdout
    assert _marks(project) == [MARK, LATER]

    _down(project)
    _postgres_only(project)
    changed = _files(project)
    assert len(baseline_files - changed) == 5
    assert len(changed - baseline_files) == 5
    assert _probe_counts(project) == (15, 5)

    # 3. The jump back, as zCloud calls it.
    project.run("pgbackrest", "switch-wal", check=False, timeout=180)
    restore = project.run_force(
        "pgbackrest", "restore", "--target-name", MARK, timeout=900
    )
    assert "Filestore rewound" in restore.stdout
    assert f"Mark '{LATER}'" in restore.stdout
    _retry(
        lambda: "f"
        in _sql(project, "SELECT pg_is_in_recovery()", check=False).lower().split(),
        timeout=300,
        interval=5,
        what="postgres to promote after the restore",
    )
    _down(project)
    _postgres_only(project)

    missing, orphans = _compare(project)
    print(f"after jump back missing/orphans: {len(missing)}/{len(orphans)}")
    assert missing == [] and orphans == baseline[1], (missing, orphans)
    assert _files(project) == baseline_files
    assert _probe_counts(project) == (20, 0)

    # 4. The mark is still there, the later one is gone.
    assert _marks(project) == [MARK]
    db = _filestore_dir(project).name
    assert _hidden(project) == [f".{db}.failed-{MARK}", f".{db}.mark-{MARK}"]
