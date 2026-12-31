"""Change statistics from WAL (`odoo pgbackrest timeline`).

The fixture in data/pgbackrest_timeline/ is real pg_waldump output of nine
synthetic changes S1-S9, one transaction each (regenerate with
make_fixture.sh). The tests feed it through the pure part of the module -
parsing, catalog mapping, classification, per-segment records - without
docker or a database.
"""

import csv
import json
from pathlib import Path

import click
import pytest

from zodoo import lib_pgbackrest_timeline as tl

DATA = Path(__file__).parent / "data" / "pgbackrest_timeline"


def _catalog_rows(name):
    with open(DATA / name) as fh:
        return [
            (int(db), int(oid), int(rfn), kind, nsp, rel)
            for db, oid, rfn, kind, nsp, rel in csv.reader(fh, delimiter="\t")
        ]


def _truth():
    with open(DATA / "truth.tsv") as fh:
        rows = list(csv.DictReader(fh, delimiter="\t"))
    out = {}
    for r in rows:
        expect = {"insert": 0, "update": 0, "delete": 0, "ddl": []}
        for part in r["expect"].split(","):
            key, val = part.split("=")
            if key == "ddl":
                expect["ddl"].append(val)
            else:
                expect[key] = int(val)
        out[int(r["xid"])] = (r["step"], r["table"], expect)
    return out


@pytest.fixture
def wal():
    return (DATA / "waldump.txt").read_text().splitlines()


@pytest.fixture
def catalog():
    # As in production: the stored catalog is from an earlier run, the
    # current snapshot is taken after the WAL was written.
    c = tl.Catalog()
    c.add_snapshot(_catalog_rows("catalog_before.tsv"))
    c.add_snapshot(_catalog_rows("catalog_after.tsv"))
    return c


@pytest.fixture
def db():
    return _catalog_rows("catalog_before.tsv")[0][0]


def _check_all_steps(events):
    truth = _truth()
    by_xid = {e["xid"]: e for e in events}
    hits = []
    for xid, (step, table, expect) in truth.items():
        tables = by_xid[xid]["tables"]
        assert list(tables) == [table], (step, tables)
        assert tables[table] == expect, (step, tables[table])
        hits.append(step)
    return hits


def test_scenario_s1_to_s9_all_recognized(wal, catalog, db):
    done, still_open = tl.parse(wal, db)
    assert not still_open
    events = tl.events_of(done, catalog)
    assert len(_check_all_steps(events)) == 9
    assert len(events) == 9


def test_transaction_split_over_two_runs(wal, catalog, db):
    """A transaction cut by the end of the archived WAL finishes next run."""
    s5 = next(x for x, (step, *_r) in _truth().items() if step == "S5")
    first_s5 = next(i for i, line in enumerate(wal) if f" {s5}, lsn" in line)
    cut = first_s5 + 20  # inside the 100 updates of S5
    done1, pending = tl.parse(wal[:cut], db)
    assert s5 in pending and s5 not in done1
    # pending survives the state file
    pending = {
        int(k): tl.Xact.from_json(json.loads(json.dumps(v.to_json())))
        for k, v in pending.items()
    }
    done2, still_open = tl.parse(wal[cut:], db, pending)
    assert not still_open
    events = tl.events_of({**done1, **done2}, catalog)
    assert len(_check_all_steps(events)) == 9


def test_truncated_table_keeps_rows_on_old_file(wal, db):
    """Only the latest snapshot known: rows written before the TRUNCATE still
    belong to sale_order, not to an unknown relation."""
    c = tl.Catalog()
    c.add_snapshot(_catalog_rows("catalog_after.tsv"))
    events = tl.events_of(tl.parse(wal, db)[0], c)
    step = {v[0]: k for k, v in _truth().items()}
    by_xid = {e["xid"]: e for e in events}
    assert by_xid[step["S2"]]["tables"]["public.sale_order"]["insert"] == 200
    assert by_xid[step["S3"]]["tables"]["public.sale_order"]["update"] == 30


def test_no_row_contents_anywhere(wal, catalog, db):
    text = "\n".join(wal)
    events = tl.events_of(tl.parse(wal, db)[0], catalog)
    record = tl.merge_segment(None, "000000010000000000000001", events)
    out = json.dumps(record)
    for value in (
        "Testkunde",
        "Neukunde",
        "example.invalid",
        "Notiz",
        "Artikel",
    ):
        assert value not in text
        assert value not in out


def test_catalog_survives_state_file(catalog):
    again = tl.Catalog.from_json(json.loads(json.dumps(catalog.to_json())))
    assert again.known == catalog.known
    assert again.current == catalog.current


def test_merge_segment_twice_is_idempotent(wal, catalog, db):
    events = tl.events_of(tl.parse(wal, db)[0], catalog)
    seg = "000000010000000000000001"
    first = tl.merge_segment(None, seg, events[:4])
    both = tl.merge_segment(first, seg, events)
    assert both["transactions"] == 9
    assert both == tl.merge_segment(both, seg, events)
    assert both["tables"]["public.partner"]["insert"] == 50
    assert both["tables"]["public.partner"]["delete"] == 25
    assert both["tables"]["public.partner"]["tx"] == 3


def test_system_activity_is_marked_not_hidden():
    events = [
        {
            "xid": 1,
            "lsn": "0/10",
            "time": "t1",
            "system": True,
            "tables": {
                "public.ir_cron": {
                    "insert": 0,
                    "update": 2,
                    "delete": 0,
                    "ddl": [],
                }
            },
        },
        {
            "xid": 2,
            "lsn": "0/20",
            "time": "t2",
            "system": False,
            "tables": {
                "public.res_partner": {
                    "insert": 0,
                    "update": 0,
                    "delete": 25,
                    "ddl": [],
                }
            },
        },
    ]
    rec = tl.merge_segment(None, "S", events)
    assert set(rec["tables"]) == {"public.ir_cron", "public.res_partner"}
    assert rec["system_transactions"] == 1
    assert tl.is_system_table("public.ir_cron_progress")
    assert tl.is_system_table("public.bus_bus")
    assert not tl.is_system_table("public.mail_mail")
    text = tl.describe(rec["tables"], {})
    assert "res_partner: 25 gelöscht" in text
    assert "Systemaktivität (1 Tabellen)" in text


def test_model_labels_fall_back_to_raw_table_name():
    models = tl.model_map(
        [
            (
                "res.partner",
                json.dumps({"en_US": "Contact", "de_DE": "Kontakt"}),
                False,
            ),
            ("sale.order", "Sales Order", False),
        ]
    )
    assert (
        tl.table_label("public.res_partner", models) == "Kontakt (res.partner)"
    )
    assert (
        tl.table_label("public.sale_order", models)
        == "Sales Order (sale.order)"
    )
    assert tl.table_label(
        "public.res_partner_res_partner_category_rel", models
    ) == ("res_partner_res_partner_category_rel")


def test_segment_arithmetic():
    assert tl.segment_of("0/1586400", 1) == "000000010000000000000001"
    assert tl.segment_of("1/FF000000", 2) == "0000000200000001000000FF"
    assert (
        tl.next_segment("0000000100000001000000FF")
        == "000000010000000200000000"
    )
    assert tl.segment_start("000000010000000200000000") == "2/0"
    assert tl.segments_between(
        "0000000100000001000000FE", "000000010000000200000000"
    ) == [
        "0000000100000001000000FE",
        "0000000100000001000000FF",
        "000000010000000200000000",
    ]


@pytest.mark.parametrize(
    "stderr",
    [
        'pg_waldump: error: could not find file "000000010000000000000002": '
        "No such file or directory\nWALDUMP_RC=1\n",
        "pg_waldump: error: error in WAL record at 0/21429F0: invalid record "
        "length at 0/2142B88: expected at least 24, got 0\nWALDUMP_RC=1\n",
        "WALDUMP_RC=0\n",
    ],
)
def test_waldump_end_of_wal_is_fine(stderr):
    tl.check_waldump_end(stderr)


@pytest.mark.parametrize(
    "stderr",
    [
        "pg_waldump: error: could not open directory: Permission denied\nWALDUMP_RC=1\n",
        "sh: pg_waldump: not found\nWALDUMP_RC=127\n",
        "",
    ],
)
def test_waldump_real_failure_is_loud(stderr):
    with pytest.raises(click.ClickException):
        tl.check_waldump_end(stderr)


# --------------------------------------------------------------------------- #
# run_update: state between runs (docker and database replaced)               #
# --------------------------------------------------------------------------- #


class _Config:
    def __init__(self, run_dir):
        self.dirs = {"run": str(run_dir)}


@pytest.fixture
def machine(tmp_path, monkeypatch, wal):
    """Fake archive: the fixture WAL lies in segment ...01."""
    import zodoo.lib_pgbackrest as pgbr

    m = {
        "last": "000000010000000000000000",
        "calls": [],
        "catalog": "catalog_before.tsv",
    }

    def waldump(_config, _stanza, segments, start):
        m["calls"].append((list(segments), start))
        lines = [
            line
            for line in wal
            if tl.lsn_to_int(line.split("lsn: ")[1].split(",")[0])
            >= tl.lsn_to_int(start)
            and tl.segment_of(line.split("lsn: ")[1].split(",")[0], 1)
            in segments
        ]
        return (
            lines,
            'pg_waldump: error: could not find file "x"\nWALDUMP_RC=1\n',
        )

    def query(_config, sql):
        if sql == tl.CATALOG_SQL:
            return _catalog_rows(m["catalog"])
        return [("res.partner", "Contact", False)]

    monkeypatch.setattr(tl, "_last_archived", lambda _c: m["last"])
    monkeypatch.setattr(tl, "_waldump", waldump)
    monkeypatch.setattr(tl, "_query", query)
    monkeypatch.setattr(pgbr, "_stanza", lambda _c: "unittest")
    m["config"] = _Config(tmp_path)
    m["dir"] = tmp_path / "pgbackrest-timeline"
    return m


def test_first_run_starts_without_backward_scan(machine):
    machine["last"] = "000000010000000000000001"
    assert tl.run_update(machine["config"], 32, out=lambda _m: None) == 0
    assert machine["calls"] == []
    state = json.loads((machine["dir"] / "state.json").read_text())
    assert state["first_segment"] == "000000010000000000000002"
    assert not (machine["dir"] / "segments").exists()


def test_incremental_runs(machine):
    quiet = lambda _m: None  # noqa: E731
    tl.run_update(machine["config"], 32, out=quiet)  # start at ...01
    machine["catalog"] = "catalog_after.tsv"
    # idle: nothing new archived, nothing fetched
    tl.run_update(machine["config"], 32, out=quiet)
    assert machine["calls"] == []

    machine["last"] = "000000010000000000000001"
    assert tl.run_update(machine["config"], 32, out=quiet) == 1
    assert machine["calls"][-1] == (["000000010000000000000001"], "0/1000000")
    seg = json.loads(
        (
            machine["dir"] / "segments" / "000000010000000000000001.json"
        ).read_text()
    )
    assert seg["transactions"] == 9
    assert seg["tables"]["public.partner"]["insert"] == 50
    assert seg["tables"]["public.memo"]["ddl"] == ["CREATE TABLE"]
    state = json.loads((machine["dir"] / "state.json").read_text())
    assert state["fetched_through"] == "000000010000000000000001"
    assert state["last_lsn"]

    # next segment archived: the last one is read again from the last record,
    # nothing is counted twice
    machine["last"] = "000000010000000000000002"
    tl.run_update(machine["config"], 32, out=quiet)
    segs, start = machine["calls"][-1]
    assert segs == ["000000010000000000000001", "000000010000000000000002"]
    assert start == state["last_lsn"]
    again = json.loads(
        (
            machine["dir"] / "segments" / "000000010000000000000001.json"
        ).read_text()
    )
    assert again == seg


def test_update_only_reads_and_writes_locally(machine, monkeypatch):
    """The cron run must not add WAL and must keep its results on the machine.

    No archive_timeout, no pg_switch_wal, no restore point, no write to the
    database: every statement of an update is a SELECT, and every file it
    writes lies below the run directory of the project.
    """
    import zodoo.tools as tools

    def no_direct_sql(*_args, **_kwargs):
        raise AssertionError("update must only use _query/_last_archived")

    monkeypatch.setattr(tools, "_execute_sql", no_direct_sql)
    statements = []
    query = tl._query

    def recording_query(config, sql):
        statements.append(sql)
        return query(config, sql)

    monkeypatch.setattr(tl, "_query", recording_query)
    quiet = lambda _m: None  # noqa: E731
    tl.run_update(machine["config"], 32, out=quiet)
    machine["last"] = "000000010000000000000001"
    assert tl.run_update(machine["config"], 32, out=quiet) == 1

    assert statements
    for sql in statements:
        assert sql.lstrip().upper().startswith("SELECT"), sql
        assert "PG_SWITCH_WAL" not in sql.upper(), sql
        assert "RESTORE_POINT" not in sql.upper(), sql

    run_dir = Path(machine["config"].dirs["run"])
    written = [p for p in run_dir.rglob("*") if p.is_file()]
    assert written
    for path in written:
        assert machine["dir"] in path.parents, path


def test_new_timeline_after_restore_is_a_gap(machine):
    quiet = lambda _m: None  # noqa: E731
    tl.run_update(machine["config"], 32, out=quiet)
    machine["last"] = "000000020000000000000003"
    tl.run_update(machine["config"], 32, out=quiet)
    state = json.loads((machine["dir"] / "state.json").read_text())
    assert state["tli"] == 2
    assert state["first_segment"] == "000000020000000000000004"
    assert state["gaps"][0]["reason"] == "new timeline"


# --------------------------------------------------------------------------- #
# cron wiring (pgbackrest/__after_settings.py)                                 #
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def after_settings():
    import importlib.util

    path = (
        Path(__file__).resolve().parents[4]
        / "pgbackrest"
        / "__after_settings.py"
    )
    spec = importlib.util.spec_from_file_location(
        "pgbackrest_after_settings_tl", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.after_settings


def _settings(**extra):
    base = {
        "DEVMODE": "0",
        "RUN_POSTGRES": "1",
        "RUN_PGBACKREST": "1",
        "PGBR_TIMELINE_CRON": "*/5 * * * *",
        "CRONJOB_PGBACKREST_TIMELINE": "*/5 * * * * odoo pgbackrest timeline update",
    }
    base.update(extra)
    return base


def test_timeline_cron_off_by_default(after_settings):
    settings = _settings()
    after_settings(settings, None)
    assert settings["CRONJOB_PGBACKREST_TIMELINE"] == ""


def test_timeline_cron_kept_when_switched_on(after_settings):
    settings = _settings(PGBR_TIMELINE="1")
    after_settings(settings, None)
    assert settings["CRONJOB_PGBACKREST_TIMELINE"].endswith("timeline update")


def test_timeline_cron_cleared_without_pgbackrest(after_settings):
    settings = _settings(PGBR_TIMELINE="1", RUN_PGBACKREST="0")
    after_settings(settings, None)
    assert settings["CRONJOB_PGBACKREST_TIMELINE"] == ""


# --------------------------------------------------------------------------- #
# jump: return point first, then the restore                                   #
# --------------------------------------------------------------------------- #

POINTS = [
    {"name": "pre_jump_20261130120000", "tli": 3, "at": 1, "jump_to": "x"}
]


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"target_time": "2026-11-30 10:00", "return_point": POINTS[0]["name"]},
    ],
)
def test_jump_needs_exactly_one_target(kwargs):
    with pytest.raises(click.UsageError):
        tl.jump_arguments(POINTS, **kwargs)


def test_jump_back_only_to_a_known_return_point_on_its_timeline():
    with pytest.raises(click.UsageError):
        tl.jump_arguments(POINTS, return_point="pitr_marker")
    # The caller's timeline does not count; the point brings its own.
    assert tl.jump_arguments(
        POINTS, return_point=POINTS[0]["name"], target_timeline=1
    ) == (None, POINTS[0]["name"], 3)


def test_jump_to_a_time_keeps_the_timeline_of_the_segment():
    assert tl.jump_arguments(
        POINTS, target_time="2026-11-30 10:00", target_timeline=2
    ) == ("2026-11-30 10:00", None, 2)
    with pytest.raises(click.UsageError):
        tl.jump_arguments(
            POINTS, target_time="2026-11-30 10:00", target_timeline=0
        )


def test_return_point_is_archived_and_kept_with_its_timeline(
    tmp_path, monkeypatch
):
    import zodoo.lib_pgbackrest as pgbr
    import zodoo.tools as tools

    sql, checks = [], []

    class _Conn:
        def clone(self, **_kw):
            return self

    class _Cfg(_Config):
        def get_odoo_conn(self):
            return _Conn()

    monkeypatch.setattr(
        tools, "_execute_sql", lambda _c, q, **_kw: sql.append(q)
    )
    monkeypatch.setattr(
        pgbr, "_pgbr", lambda _c, args, **_kw: checks.append(args)
    )
    monkeypatch.setattr(tl, "current_timeline", lambda _c: 2)
    config = _Cfg(tmp_path)

    point = tl.set_return_point(config, "2026-11-30 10:00:00+00:00")

    assert point["tli"] == 2 and point["name"].startswith("pre_jump_")
    assert sql == [
        f"SELECT pg_create_restore_point('{point['name']}')",
        "SELECT pg_switch_wal()",
    ]
    assert checks == [["check"]]
    assert tl.return_points(config) == [point]
    assert point["expires_at"] == point["at"] + 7 * 86400


def test_return_point_days_setting(tmp_path):
    config = _Config(tmp_path)
    assert tl._return_point_days(config) == 7
    config.pgbr_timeline_return_point_days = "2"
    assert tl._return_point_days(config) == 2
    # A missing or unusable value falls back to the default, so a typo in
    # the setting cannot break the cron run.
    config.pgbr_timeline_return_point_days = ""
    assert tl._return_point_days(config) == 7
    config.pgbr_timeline_return_point_days = "kaputt"
    assert tl._return_point_days(config) == 7


def test_expired_points_are_hidden_and_refused(tmp_path):
    config = _Config(tmp_path)
    now = 1_000_000
    tl._write_json(
        tl.timeline_dir(config) / "return_points.json",
        [
            {
                "name": "pre_jump_a",
                "tli": 1,
                "at": now - 100,
                "jump_to": "x",
                "expires_at": now + 100,
            },
            {
                "name": "pre_jump_b",
                "tli": 1,
                "at": now - 100,
                "jump_to": "x",
                "expires_at": now - 1,
            },
        ],
    )

    kept = tl.return_points(config, now=now)
    assert [p["name"] for p in kept] == ["pre_jump_a"]
    # show --json lists the kept ones, and jump refuses the expired by name.
    with pytest.raises(click.UsageError):
        tl.jump_arguments(kept, return_point="pre_jump_b")


def test_purge_removes_expired_and_expires_old_points(tmp_path):
    config = _Config(tmp_path)
    now = 1_000_000
    tl._write_json(
        tl.timeline_dir(config) / "return_points.json",
        [
            {
                "name": "pre_jump_a",
                "tli": 1,
                "at": 1,
                "jump_to": "x",
                "expires_at": now + 10,
            },
            {
                "name": "pre_jump_b",
                "tli": 1,
                "at": 1,
                "jump_to": "x",
                "expires_at": now - 10,
            },
            # Written before the retention existed: no expiry yet.
            {"name": "pre_jump_c", "tli": 1, "at": 1, "jump_to": "x"},
        ],
    )
    gemeldet = []

    removed = tl.purge_return_points(config, gemeldet.append, now=now)

    assert removed == 1
    assert gemeldet and "pre_jump_b" in gemeldet[0]
    kept = tl.return_points(config, now=now)
    assert [p["name"] for p in kept] == ["pre_jump_a", "pre_jump_c"]
    c = next(p for p in kept if p["name"] == "pre_jump_c")
    assert c["expires_at"] == now + 7 * 86400


def test_purge_is_quiet_without_points(tmp_path):
    config = _Config(tmp_path)
    assert tl.purge_return_points(config, now=1_000_000) == 0


def test_restore_names_the_timeline_of_an_older_branch(monkeypatch):
    import zodoo.lib_pgbackrest as pgbr

    calls = []
    monkeypatch.setattr(pgbr.Commands, "invoke", lambda *a, **kw: None)
    monkeypatch.setattr(pgbr, "__dc", lambda *a, **kw: None)
    monkeypatch.setattr(
        pgbr, "_pgbr_oneoff", lambda _c, args: calls.append(args)
    )
    monkeypatch.setattr(pgbr, "_wait_until_promoted", lambda _c: True)

    class _Cfg:
        force = True
        # The restore looks for a filestore mark under ODOO_FILES (main's
        # marks feature); a timeline jump has none - the filestore stays.
        ODOO_FILES = None

    pgbr._perform_restore(
        None, _Cfg(), None, None, "pre_jump_1", target_timeline=3
    )
    pgbr._perform_restore(
        None, _Cfg(), None, "2026-11-30 10:00:00+00:00", None
    )

    first = calls[0]
    assert first[first.index("--target-timeline") + 1] == "3"
    assert "--target-timeline" not in calls[1]
