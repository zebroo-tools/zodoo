"""End-to-end: `odoo pgbackrest timeline` against a live pgBackRest stack.

The unit tests feed recorded pg_waldump output. What they cannot show: that
archive-get and pg_waldump really run in the postgres container, that the
catalog and ir_model queries work on a real Odoo database, and that a run
after a WAL switch picks up exactly the new segment.
"""

import json
import shutil
from pathlib import Path

import pytest

from .conftest import requires_full_stack
from .test_lib_pgbackrest import _retry, _sql

MARKER = "timeline-e2e-secret-value"


def _show(project, *args):
    out = project.run(
        "pgbackrest", "timeline", "show", "--json", *args, timeout=120
    )
    return json.loads(
        out.stdout[out.stdout.index("{") : out.stdout.rindex("}") + 1]
    )


def _run_dir(project):
    return Path.home() / ".odoo" / "run" / project.name / "pgbackrest-timeline"


@pytest.mark.slow
@requires_full_stack
def test_e2e_timeline_counts_the_changes_of_a_new_segment(pgbackrest_project):
    project = pgbackrest_project
    # The run dir outlives `down -v`; a state of an earlier run of this test
    # project would make the first run here "up to date".
    shutil.rmtree(_run_dir(project), ignore_errors=True)
    settings = Path.home() / ".odoo" / f"settings.{project.name}"
    with settings.open("a") as fh:
        fh.write("\nPGBR_TIMELINE=1\n")
    # The CLI reads the merged settings that only `reload` regenerates.
    project.run("reload", timeout=300)

    # Archiving must work before anything can be read from the archive.
    _retry(
        lambda: project.run(
            "pgbackrest", "check", check=False, timeout=180
        ).returncode
        == 0,
        timeout=600,
        interval=15,
        what="pgbackrest check",
    )

    # First run: starts after the last archived segment, reads nothing old.
    project.run("pgbackrest", "timeline", "update", timeout=300)
    state = json.loads((_run_dir(project) / "state.json").read_text())
    assert state["first_segment"]
    assert not list((_run_dir(project) / "segments").glob("*.json"))

    _sql(project, "DROP TABLE IF EXISTS timeline_e2e")
    _sql(project, "CREATE TABLE timeline_e2e (id int, note text)")
    _sql(
        project,
        f"INSERT INTO timeline_e2e SELECT g, '{MARKER}' FROM generate_series(1, 30) g",
    )
    _sql(project, "DELETE FROM timeline_e2e WHERE id <= 25")
    _sql(project, "UPDATE res_partner SET write_date = now() WHERE id = 1")
    project.run("pgbackrest", "switch-wal", check=False, timeout=180)

    def _counted():
        project.run("pgbackrest", "timeline", "update", timeout=600)
        segs = _show(project)["segments"]
        tables = {}
        for s in segs:
            for name, v in s["tables"].items():
                agg = tables.setdefault(
                    name, {"insert": 0, "delete": 0, "update": 0, "ddl": []}
                )
                for k in ("insert", "delete", "update"):
                    agg[k] += v[k]
                agg["ddl"] += v["ddl"]
        return tables if "public.timeline_e2e" in tables else None

    tables = _retry(
        _counted, timeout=600, interval=20, what="segment in timeline"
    )

    t = tables["public.timeline_e2e"]
    assert (t["insert"], t["delete"]) == (30, 25), t
    assert "CREATE TABLE" in t["ddl"], t
    assert tables["public.res_partner"]["update"] >= 1, tables

    shown = _show(project)
    assert shown["enabled"] is True
    assert shown["models"]["res_partner"]["model"] == "res.partner"

    # Counts only: the row values never reach the statistics.
    for path in _run_dir(project).rglob("*.json"):
        assert MARKER not in path.read_text(), path

    # Incremental: a second run right after the first fetches nothing. The
    # first one may still pick up the segment closed by the WAL switch above.
    project.run("pgbackrest", "timeline", "update", timeout=300)
    out = project.run("pgbackrest", "timeline", "update", timeout=300)
    assert "up to date" in out.stdout, out.stdout


def _wait_read_write(project):
    _retry(
        lambda: project.run(
            "psql", "--sql", "SELECT 1", check=False, timeout=60
        ).returncode
        == 0,
        timeout=300,
        interval=5,
        what="postgres to accept connections after the jump",
    )
    _retry(
        lambda: "f"
        in _sql(project, "SELECT pg_is_in_recovery()", check=False)
        .lower()
        .split(),
        timeout=300,
        interval=5,
        what="postgres to finish recovery and promote",
    )


def _rows(project):
    out = _sql(project, "SELECT count(*) FROM timeline_jump_e2e", check=False)
    counts = [
        line.strip() for line in out.splitlines() if line.strip().isdigit()
    ]
    assert counts, f"no row count in: {out!r}"
    return int(counts[0])


@pytest.mark.slow
@requires_full_stack
def test_e2e_timeline_jump_and_return_point(pgbackrest_project):
    """Jump to a point in time, then back with the return point.

    The way the portal does it: a commit time as the statistics show it
    (UTC, no zone, `+00` appended), and the return point by its name.
    """
    project = pgbackrest_project
    settings = Path.home() / ".odoo" / f"settings.{project.name}"
    if "PGBR_TIMELINE=1" not in settings.read_text():
        with settings.open("a") as fh:
            fh.write("\nPGBR_TIMELINE=1\n")
        project.run("reload", timeout=300)

    # A restore needs a full backup to start from.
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

    _sql(project, "DROP TABLE IF EXISTS timeline_jump_e2e")
    _sql(project, "CREATE TABLE timeline_jump_e2e (id int)")
    _sql(
        project,
        "INSERT INTO timeline_jump_e2e SELECT g FROM generate_series(1, 5) g",
    )
    target = _sql(
        project,
        "SELECT to_char(now() at time zone 'utc', 'YYYY-MM-DD HH24:MI:SS.US')",
    ).split("\n")
    target = next(line.strip() for line in target if line.strip()[:2] == "20")
    # The change to undo, strictly after the target.
    _sql(project, "SELECT pg_sleep(1)")
    _sql(project, "DELETE FROM timeline_jump_e2e")
    project.run("pgbackrest", "switch-wal", check=False, timeout=180)

    project.run_force(
        "pgbackrest",
        "timeline",
        "jump",
        "--target-time",
        f"{target}+00",
        timeout=900,
    )
    _wait_read_write(project)
    assert _rows(project) == 5

    points = _show(project)["return_points"]
    assert points, "the jump left no return point"
    point = points[-1]
    assert point["name"].startswith("pre_jump_")

    # Back to the state right before the jump: the rows are gone again.
    project.run_force(
        "pgbackrest",
        "timeline",
        "jump",
        "--return-point",
        point["name"],
        timeout=900,
    )
    _wait_read_write(project)
    assert _rows(project) == 0
