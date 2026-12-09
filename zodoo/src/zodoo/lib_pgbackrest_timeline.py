"""Change statistics per archived WAL segment (``odoo pgbackrest timeline``).

What it answers: "what changed in my database, and when?" - per WAL segment
and per transaction, as counts only: which tables, how many rows inserted,
updated, deleted, and which tables were created, dropped, truncated or
altered. That is what a customer needs to pick a point in time for a
point-in-time recovery ("before the 25 partners were deleted").

What it deliberately does NOT know:

* row contents. Physical WAL (wal_level=replica) carries pages, not values,
  and pg_waldump prints only block references. Nothing here ever reads a row.
* who made the change. WAL has no application user.
* row counts for TRUNCATE. A truncate swaps the relation file; the old rows
  never appear in the WAL one by one.
* anything before the first run. There is no backward scan of the archive:
  the statistics start with the first segment archived after
  ``PGBR_TIMELINE=1`` was switched on.

How it works, incrementally (run from cron, see ``PGBR_TIMELINE_CRON``):

1. ``pg_stat_archiver.last_archived_wal`` says how far the archive is.
2. The segments from the stored position up to that one are fetched with
   ``pgbackrest archive-get`` inside the postgres container (it has both
   pgbackrest and pg_waldump) into a temporary directory and decoded with
   ``pg_waldump -s <next lsn>``. Nothing is written to the database, so the
   analysis itself creates no WAL.
3. Relation file numbers are mapped to table names through a catalog snapshot
   taken on every run (and kept, so names survive truncates and rewrites),
   table names to Odoo models through ``ir_model``.
4. Transactions still open at the end of the decoded WAL are kept in the
   state file and finished on the next run - a transaction may well start in
   one segment and commit in the next.

The result lives only on this machine, below the project's run directory.
"""

import collections
import json
import os
import re
import subprocess
import time
from pathlib import Path

import click

# --------------------------------------------------------------------------- #
# pure part: parsing and classification (no docker, no database)              #
# --------------------------------------------------------------------------- #

CATALOG_SQL = r"""
SELECT (SELECT oid FROM pg_database WHERE datname = current_database()),
       c.oid, pg_relation_filenode(c.oid), c.relkind, n.nspname,
       coalesce(t.relname, i.relname, c.relname)
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_class t ON t.reltoastrelid = c.oid
LEFT JOIN pg_index x ON x.indexrelid = c.oid
LEFT JOIN pg_class i ON i.oid = x.indrelid
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND pg_relation_filenode(c.oid) IS NOT NULL
"""

MODELS_SQL = (
    "SELECT model, name::text, coalesce(transient, false) FROM ir_model"
)

RE_LINE = re.compile(
    r"rmgr: (?P<rmgr>\S+)\s+len \(rec/tot\):\s+\d+/\s*\d+, tx:\s+(?P<xid>\d+), "
    r"lsn: (?P<lsn>[0-9A-F]+/[0-9A-F]+), prev \S+, desc: (?P<desc>.*)$"
)
RE_REL = re.compile(r"blkref #0: rel \d+/(?P<db>\d+)/(?P<rfn>\d+)")
RE_COMMIT = re.compile(
    r"^(COMMIT|ABORT) (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?)(?: [A-Z+\-0-9]+)?"
)
RE_DROPPED = re.compile(r"rels: ((?:base/\d+/\d+ ?)+)")
RE_CREATE = re.compile(r"^CREATE base/(\d+)/(\d+)")
RE_LOCK = re.compile(r"^LOCK xid \d+ db (\d+) rel (\d+)")
RE_NTUPLES = re.compile(r"ntuples: (\d+)")
RE_SEGMENT = re.compile(r"^[0-9A-F]{24}$")

# relfilenode of pg_class itself: a mapped catalog, stable across versions.
PG_CLASS = 1259
FIRST_NORMAL_OID = 16384
WAL_SEGMENT_SIZE = 16 * 1024 * 1024
UNKNOWN = "?"

# Tables written by Odoo's own housekeeping, not by anybody's work. They are
# shown - no changed table is ever hidden - but grouped as "system activity"
# and folded away by default. Measured on an idle Odoo 19 (task 6652): 235 of
# 245 transactions in three hours touched only ir_cron/ir_cron_progress.
SYSTEM_PREFIXES = ("ir_cron", "bus_bus", "pg_", "orm_signaling_")

KINDS = ("insert", "update", "delete")


def is_system_table(table):
    return table.split(".")[-1].startswith(SYSTEM_PREFIXES)


def lsn_to_int(lsn):
    hi, lo = lsn.split("/")
    return (int(hi, 16) << 32) | int(lo, 16)


def int_to_lsn(value):
    return f"{value >> 32:X}/{value & 0xFFFFFFFF:X}"


def segment_of(lsn, tli):
    """WAL file name holding ``lsn`` (16 MiB segments)."""
    seg = lsn_to_int(lsn) // WAL_SEGMENT_SIZE
    per_id = 0x100000000 // WAL_SEGMENT_SIZE
    return f"{tli:08X}{seg // per_id:08X}{seg % per_id:08X}"


def segment_start(name):
    per_id = 0x100000000 // WAL_SEGMENT_SIZE
    seg = int(name[8:16], 16) * per_id + int(name[16:24], 16)
    return int_to_lsn(seg * WAL_SEGMENT_SIZE)


def next_segment(name):
    per_id = 0x100000000 // WAL_SEGMENT_SIZE
    seg = int(name[8:16], 16) * per_id + int(name[16:24], 16) + 1
    return f"{name[:8]}{seg // per_id:08X}{seg % per_id:08X}"


def segments_between(first, last):
    """All segment names from ``first`` to ``last`` inclusive (same timeline)."""
    out, cur = [], first
    while cur <= last:
        out.append(cur)
        cur = next_segment(cur)
    return out


class Xact:
    """What one transaction did, as counters. Never any row data."""

    def __init__(self, xid):
        self.xid = xid
        self.time = None
        self.status = None
        self.commit_lsn = None
        self.ops = collections.defaultdict(collections.Counter)
        self.created = set()
        self.dropped = set()
        self.locks = set()
        # row changes on pg_class itself, by kind: an INSERT there is a new
        # relation, an UPDATE a changed one (new filenode, new column count).
        self.pg_class = collections.Counter()

    def to_json(self):
        return {
            "xid": self.xid,
            "ops": {str(k): dict(v) for k, v in self.ops.items()},
            "created": sorted(self.created),
            "dropped": sorted(self.dropped),
            "locks": sorted(self.locks),
            "pg_class": dict(self.pg_class),
        }

    @classmethod
    def from_json(cls, data):
        x = cls(int(data["xid"]))
        for rfn, cnt in data.get("ops", {}).items():
            x.ops[int(rfn)].update(cnt)
        x.created = set(data.get("created", []))
        x.dropped = set(data.get("dropped", []))
        x.locks = set(data.get("locks", []))
        x.pg_class.update(data.get("pg_class", {}))
        return x


def parse(lines, db, pending=None, after=None):
    """pg_waldump lines -> (committed/aborted xacts, still open xacts).

    ``pending`` carries transactions that were still open at the end of the
    previous run; records at or before LSN ``after`` were read by that run
    already and are skipped.
    """
    xacts = dict(pending or {})
    after = lsn_to_int(after) if after else -1
    for line in lines:
        m = RE_LINE.search(line)
        if not m or lsn_to_int(m["lsn"]) <= after:
            continue
        xid = int(m["xid"])
        if xid == 0:
            continue
        rmgr, desc = m["rmgr"], m["desc"]
        x = xacts.get(xid)
        if x is None:
            x = xacts[xid] = Xact(xid)
        op = desc.split()[0] if desc else ""
        if rmgr == "Transaction":
            c = RE_COMMIT.match(desc)
            if c:
                x.status, x.time = c.group(1), c.group(2)
                x.commit_lsn = m["lsn"]
                d = RE_DROPPED.search(desc)
                if d:
                    for f in d.group(1).split():
                        fdb, frfn = f.split("/")[1:]
                        if int(fdb) == db:
                            x.dropped.add(int(frfn))
            continue
        if rmgr == "Storage":
            c = RE_CREATE.match(desc)
            if c and int(c.group(1)) == db:
                x.created.add(int(c.group(2)))
            continue
        if rmgr == "Standby":
            c = RE_LOCK.match(desc)
            if c and int(c.group(1)) == db:
                x.locks.add(int(c.group(2)))
            continue
        if rmgr not in ("Heap", "Heap2"):
            continue
        r = RE_REL.search(desc)
        if not r or int(r["db"]) != db:
            continue
        rfn = int(r["rfn"])
        cnt = 1
        if op.startswith("INSERT"):
            kind = "insert"
        elif op == "MULTI_INSERT":
            n = RE_NTUPLES.search(desc)
            kind, cnt = "insert", int(n.group(1)) if n else 1
        elif op.startswith(("UPDATE", "HOT_UPDATE")):
            kind = "update"
        elif op.startswith("DELETE"):
            kind = "delete"
        else:
            continue  # LOCK, INPLACE, PRUNE, VISIBLE, ... change no row
        if rfn == PG_CLASS:
            x.pg_class[kind] += cnt
        else:
            x.ops[rfn][kind] += cnt
    done = {k: v for k, v in xacts.items() if v.status}
    still_open = {k: v for k, v in xacts.items() if not v.status}
    return done, still_open


class Catalog:
    """relfilenode -> table, accumulated over all catalog snapshots seen.

    A snapshot is taken on every run, but the WAL it is applied to is older -
    without archive_timeout a segment can be archived hours after it was
    written. So the snapshot is only used for names and for "does this table
    still exist"; what happened (created, truncated, dropped) is read from
    the WAL itself.
    """

    def __init__(self, known=None, current=None):
        # rfn -> (oid, relkind, "nsp.table")
        self.known = {int(k): tuple(v) for k, v in (known or {}).items()}
        self.current = set(current or [])

    def add_snapshot(self, rows):
        self.current = {
            int(oid) for _db, oid, _rfn, kind, _n, _t in rows if kind == "r"
        }
        for _db, oid, rfn, kind, nsp, name in rows:
            self.known[int(rfn)] = (int(oid), kind, f"{nsp}.{name}")

    def by_oid(self):
        out = {}
        for rfn, (oid, kind, name) in self.known.items():
            out.setdefault(oid, (kind, name, set()))[2].add(rfn)
        return out

    def learn_rewrites(self, xacts):
        """Map the old files of rewritten tables back to their table.

        After a TRUNCATE (or VACUUM FULL, CLUSTER, a rewriting ALTER) the
        snapshot only knows the new file; rows changed before the rewrite sit
        on the old one. The rewriting transaction locks the table, creates
        the new file and drops the old: when exactly one table is involved,
        the dropped files belong to it.
        """
        oids = self.by_oid()
        for x in xacts:
            tables = [
                o
                for o in x.locks
                if o in oids and oids[o][0] == "r" and oids[o][2] & x.created
            ]
            if len(tables) != 1:
                continue
            kind, name, _files = oids[tables[0]]
            for rfn in x.dropped:
                self.known.setdefault(rfn, (tables[0], kind, name))

    def to_json(self):
        return {
            "known": {str(k): list(v) for k, v in self.known.items()},
            "current": sorted(self.current),
        }

    @classmethod
    def from_json(cls, data):
        return cls(data.get("known"), data.get("current"))


def classify(xact, catalog, oids=None):
    """One committed transaction -> {table: {insert, update, delete, ddl}}."""
    oids = oids if oids is not None else catalog.by_oid()
    per_table = collections.defaultdict(
        lambda: {"insert": 0, "update": 0, "delete": 0, "ddl": set()}
    )
    for rfn, cnt in xact.ops.items():
        entry = catalog.known.get(rfn)
        if entry is None:
            if rfn < FIRST_NORMAL_OID:
                continue  # system catalog row, e.g. pg_attribute
            name, kind = f"unbekannte Relation {rfn}", UNKNOWN
        else:
            _oid, kind, name = entry
        # Only real table rows count. Index entries and TOAST chunks are
        # physical side effects, not rows somebody changed.
        if kind not in ("r", UNKNOWN):
            continue
        for k in KINDS:
            per_table[name][k] += cnt.get(k, 0)
    for oid in xact.locks:
        if oid not in oids:
            continue
        kind, name, files = oids[oid]
        if kind != "r":
            continue
        new_file = bool(files & xact.created)
        if oid not in catalog.current and (
            xact.pg_class["delete"] or files & xact.dropped
        ):
            per_table[name]["ddl"].add("DROP TABLE")
        elif new_file and xact.pg_class["insert"] and not files & xact.dropped:
            per_table[name]["ddl"].add("CREATE TABLE")
        elif new_file:
            # Same WAL picture for VACUUM FULL, CLUSTER and a rewriting
            # ALTER TABLE: a new file replaces the old one.
            per_table[name]["ddl"].add("TRUNCATE")
        elif xact.pg_class["update"] or xact.pg_class["insert"]:
            per_table[name]["ddl"].add("ALTER TABLE")
    return {
        name: {**{k: v[k] for k in KINDS}, "ddl": sorted(v["ddl"])}
        for name, v in per_table.items()
        if v["insert"] or v["update"] or v["delete"] or v["ddl"]
    }


def events_of(xacts, catalog):
    """Committed transactions -> events sorted by commit LSN."""
    catalog.learn_rewrites(x for x in xacts.values() if x.status == "COMMIT")
    oids = catalog.by_oid()
    events = []
    for x in sorted(xacts.values(), key=lambda v: lsn_to_int(v.commit_lsn)):
        if x.status != "COMMIT":
            continue
        tables = classify(x, catalog, oids)
        if not tables:
            continue
        events.append(
            {
                "time": x.time,
                "lsn": x.commit_lsn,
                "xid": x.xid,
                "system": all(is_system_table(t) for t in tables),
                "tables": tables,
            }
        )
    return events


def summarize(events):
    """Events of one segment -> per table totals."""
    tables = {}
    for ev in events:
        for name, v in ev["tables"].items():
            t = tables.setdefault(
                name,
                {"tx": 0, "insert": 0, "update": 0, "delete": 0, "ddl": []},
            )
            t["tx"] += 1
            for k in KINDS:
                t[k] += v[k]
            t["ddl"] = sorted(set(t["ddl"]) | set(v["ddl"]))
    return tables


def merge_segment(old, segment, events):
    """Add events to a segment record; a segment may be filled by two runs."""
    seen = {e["xid"] for e in (old or {}).get("events", [])}
    all_events = list((old or {}).get("events", [])) + [
        e for e in events if e["xid"] not in seen
    ]
    all_events.sort(key=lambda e: lsn_to_int(e["lsn"]))
    times = [e["time"] for e in all_events]
    return {
        "segment": segment,
        "from": min(times) if times else None,
        "to": max(times) if times else None,
        "transactions": len(all_events),
        "system_transactions": sum(1 for e in all_events if e["system"]),
        "tables": summarize(all_events),
        "events": all_events,
    }


def model_map(rows):
    """ir_model rows -> {table: {"model": ..., "name": ..., "transient": ...}}.

    The table name is derived as Odoo does by default (dots to underscores).
    Models with an explicit ``_table`` and many2many relation tables are not
    found this way and are shown with their raw table name.
    """
    out = {}
    for model, name, transient in rows:
        label = name
        try:
            parsed = json.loads(name)
            if isinstance(parsed, dict):
                label = parsed.get("de_DE") or parsed.get("en_US") or model
        except (TypeError, ValueError):
            pass
        out[model.replace(".", "_")] = {
            "model": model,
            "name": label,
            "transient": bool(transient),
        }
    return out


def table_label(table, models):
    """'public.res_partner' -> 'Kontakt (res.partner)', else the raw name."""
    short = table.split(".", 1)[-1]
    m = models.get(short)
    if not m:
        return short
    return f"{m['name']} ({m['model']})"


def last_record_lsn(lines):
    """Start LSN of the last record pg_waldump decoded, or None."""
    for line in reversed(lines):
        m = RE_LINE.search(line)
        if m:
            return m["lsn"]
    return None


def check_waldump_end(stderr):
    """Fail unless pg_waldump stopped at the end of the fetched WAL.

    pg_waldump never ends cleanly on a live archive: it reads until the WAL
    runs out and reports that as an error - either the next segment file is
    not there, or the last record is cut off. Everything else (a damaged
    record in the middle, a wrong start position, a missing tool) must not be
    mistaken for "done".
    """
    rc = re.search(r"WALDUMP_RC=(\d+)", stderr or "")
    if rc is None:
        raise click.ClickException(
            f"pg_waldump did not run: {stderr.strip()[-500:]}"
        )
    if rc.group(1) == "0":
        return
    errors = [
        line
        for line in stderr.splitlines()
        if "error" in line and not line.startswith("WALDUMP_RC=")
    ]
    expected = (
        "could not find file",
        "invalid record length",
        "record with incorrect prev-link",
        "invalid magic number",
        "contrecord is requested",
    )
    if errors and all(any(e in line for e in expected) for line in errors):
        return
    raise click.ClickException(f"pg_waldump failed: {stderr.strip()[-500:]}")


# --------------------------------------------------------------------------- #
# the impure part: state on disk, docker, database                            #
# --------------------------------------------------------------------------- #


def timeline_dir(config):
    run_dir = config.dirs.get("run")
    if not run_dir:
        raise click.ClickException("no run directory for this project")
    return Path(run_dir) / "pgbackrest-timeline"


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".neu")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    tmp.chmod(0o644)
    os.replace(tmp, path)


def _read_json(path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def _query(config, sql):
    from .tools import _execute_sql

    return _execute_sql(config.get_odoo_conn(), sql, fetchall=True) or []


def _last_archived(config):
    from .tools import _execute_sql

    row = _execute_sql(
        config.get_odoo_conn().clone(dbname="postgres"),
        "SELECT last_archived_wal FROM pg_stat_archiver",
        fetchone=True,
    )
    name = (row or [None])[0]
    # .history/.partial/.backup files are archived too; only segments count.
    return name if name and RE_SEGMENT.match(name) else None


def _waldump(config, stanza, segments, start_lsn):
    """Fetch segments from the archive and decode them, in the postgres container.

    Returns (stdout lines, stderr). The temporary directory is removed in any
    case. pg_waldump always ends with an error where the fetched WAL runs
    out; ``check_waldump_end`` tells that from a real failure.
    """
    from .tools import __get_cmd

    script = (
        "set -e; d=$(mktemp -d); trap 'rm -rf \"$d\"' EXIT; "
        'for s in "$@"; do pgbackrest --stanza="$STANZA" archive-get '
        '"$s" "$d/$s" >/dev/null; done; '
        'set +e; TZ=UTC pg_waldump -p "$d" -s "$START"; '
        'echo "WALDUMP_RC=$?" >&2'
    )
    cmd = (
        __get_cmd(config)
        + [
            "exec",
            "-T",
            "--user",
            "postgres",
            "-e",
            f"STANZA={stanza}",
            "-e",
            f"START={start_lsn}",
            "postgres",
            "sh",
            "-c",
            script,
            "waldump",
        ]
        + list(segments)
    )
    proc = subprocess.run(cmd, capture_output=True, encoding="utf-8")
    if proc.returncode != 0:
        raise click.ClickException(
            f"fetching WAL from the archive failed: {proc.stderr.strip()[-500:]}"
        )
    return proc.stdout.splitlines(), proc.stderr


def run_update(config, max_segments, out=click.echo):
    """One incremental step. Returns the number of segments processed.

    State between runs: ``fetched_through`` is the last segment read,
    ``last_lsn`` the start of the last record decoded. The next run fetches
    again from the segment holding that record, because a record (possibly a
    commit) can start at the end of one segment and continue in the next -
    pg_waldump can only decode it once both files are there.
    """
    from .lib_pgbackrest import _stanza

    base = timeline_dir(config)
    # Return points past their retention go first, whatever the archive did.
    purge_return_points(config, out)
    state_path = base / "state.json"
    state = _read_json(state_path)
    last = _last_archived(config)
    if not last:
        out("timeline: nothing archived yet")
        return 0
    tli = int(last[:8], 16)

    snapshot = [
        (int(db), int(oid), int(rfn), kind, nsp, name)
        for db, oid, rfn, kind, nsp, name in _query(config, CATALOG_SQL)
    ]
    db = snapshot[0][0] if snapshot else None
    _write_json(base / "models.json", model_map(_query(config, MODELS_SQL)))

    if state is None or state.get("tli") != tli:
        # First run, or a new timeline after a restore: begin with the next
        # segment. No backward scan - the statistics start here.
        catalog = Catalog()
        catalog.add_snapshot(snapshot)
        gaps = (state or {}).get("gaps", [])
        if state:
            gaps.append(
                {
                    "at": int(time.time()),
                    "reason": "new timeline",
                    "from_tli": state.get("tli"),
                    "to_tli": tli,
                }
            )
        state = {
            "tli": tli,
            "started_at": (state or {}).get("started_at") or int(time.time()),
            "first_segment": next_segment(last),
            "fetched_through": last,
            "last_lsn": None,
            "pending": {},
            "catalog": catalog.to_json(),
            "gaps": gaps,
        }
        _write_json(state_path, state)
        out(f"timeline: started, first segment {state['first_segment']}")
        return 0

    if last <= state["fetched_through"]:
        out("timeline: up to date")
        return 0

    if state["last_lsn"]:
        first = segment_of(state["last_lsn"], tli)
        start = state["last_lsn"]
    else:
        first = next_segment(state["fetched_through"])
        start = segment_start(first)
    # The re-read segment does not count against the limit.
    segments = segments_between(first, last)[: max_segments + 1]

    catalog = Catalog.from_json(state["catalog"])
    catalog.add_snapshot(snapshot)
    pending = {int(k): Xact.from_json(v) for k, v in state["pending"].items()}

    lines, stderr = _waldump(config, _stanza(config), segments, start)
    check_waldump_end(stderr)
    done, still_open = parse(lines, db, pending, after=state["last_lsn"])
    events = events_of(done, catalog)

    per_segment = collections.defaultdict(list)
    for ev in events:
        per_segment[segment_of(ev["lsn"], tli)].append(ev)
    for seg in sorted(per_segment):
        path = base / "segments" / f"{seg}.json"
        _write_json(
            path, merge_segment(_read_json(path), seg, per_segment[seg])
        )

    state.update(
        {
            "fetched_through": segments[-1],
            "last_lsn": last_record_lsn(lines) or state["last_lsn"],
            "pending": {str(k): v.to_json() for k, v in still_open.items()},
            "catalog": catalog.to_json(),
            "updated_at": int(time.time()),
        }
    )
    _write_json(state_path, state)
    out(
        f"timeline: {len(segments)} segment(s) up to {segments[-1]}, "
        f"{len(events)} transaction(s)"
    )
    return len(segments)


RETURN_POINT_PREFIX = "pre_jump_"


def current_timeline(config):
    """Timeline the cluster writes on now (first 8 hex digits of its WAL file)."""
    from .tools import _execute_sql

    row = _execute_sql(
        config.get_odoo_conn().clone(dbname="postgres"),
        "SELECT pg_walfile_name(pg_current_wal_lsn())",
        fetchone=True,
    )
    return int(row[0][:8], 16)


RETURN_POINT_DAYS_DEFAULT = 7


def _return_point_days(config):
    """How long a return point stays a way back (days).

    PGBR_TIMELINE_RETURN_POINT_DAYS; a missing or unusable value falls back
    to the default, so a typo in the setting cannot break the cron run.
    """
    try:
        days = int(getattr(config, "pgbr_timeline_return_point_days", None))
    except (TypeError, ValueError):
        days = 0
    return days if days > 0 else RETURN_POINT_DAYS_DEFAULT


def _point_expired(point, now):
    """A point at or past its expiry. Points written before the retention
    existed carry no expiry - the next purge gives them one, and until then
    they stay a way back."""
    expires = point.get("expires_at")
    return expires is not None and now >= expires


def return_points(config, now=None):
    """Return points still within their retention (see purge_return_points)."""
    now = time.time() if now is None else now
    points = _read_json(timeline_dir(config) / "return_points.json", [])
    return [p for p in points if not _point_expired(p, now)]


def purge_return_points(config, out=None, now=None):
    """Drop return points past their retention. Returns how many were removed.

    Runs with every timeline update. Gone means gone as a way back: the
    point is no longer listed and `jump --return-point` refuses it. The WAL
    behind it stays in the archive until the repository retention ends -
    pgBackRest expires whole backups, never a single point.
    """
    now = int(time.time()) if now is None else int(now)
    path = timeline_dir(config) / "return_points.json"
    points = _read_json(path, [])
    if not points:
        return 0
    days = _return_point_days(config)
    kept, removed, changed = [], 0, False
    for p in points:
        if p.get("expires_at") is None:
            p = dict(p, expires_at=now + days * 86400)
            changed = True
        if now < p["expires_at"]:
            kept.append(p)
        else:
            removed += 1
            changed = True
            if out:
                out(
                    f"timeline: return point {p['name']} past its "
                    "retention, removed"
                )
    if changed:
        _write_json(path, kept)
    return removed


def set_return_point(config, jump_to):
    """Mark the current state before a jump, so the jump can be undone.

    A named restore point on the current timeline, its segment forced into
    the archive. The timeline is kept with it: after the jump postgres writes
    on a new timeline, and the point is only reachable when the old one is
    named on the way back. The point is a way back for
    PGBR_TIMELINE_RETURN_POINT_DAYS days (default 7); the timeline cron
    removes it afterwards (purge_return_points).
    """
    from .lib_pgbackrest import _pgbr
    from .tools import _execute_sql

    name = RETURN_POINT_PREFIX + time.strftime("%Y%m%d%H%M%S", time.gmtime())
    tli = current_timeline(config)
    _execute_sql(
        config.get_odoo_conn(), f"SELECT pg_create_restore_point('{name}')"
    )
    _execute_sql(
        config.get_odoo_conn().clone(dbname="postgres"),
        "SELECT pg_switch_wal()",
    )
    # Returns once the segment holding the point is in the repository.
    _pgbr(config, ["check"], interactive=False)
    now = int(time.time())
    point = {
        "name": name,
        "tli": tli,
        "at": now,
        "jump_to": jump_to,
        "expires_at": now + _return_point_days(config) * 86400,
    }
    path = timeline_dir(config) / "return_points.json"
    _write_json(path, _read_json(path, []) + [point])
    return point


def jump_arguments(
    points, target_time=None, return_point=None, target_timeline=None
):
    """Check the jump target. Returns (target_time, target_name, target_timeline).

    A return point is only accepted by a name this machine wrote itself, and
    always with its own timeline - a caller cannot steer the restore to an
    arbitrary named point or branch that way.
    """
    if bool(target_time) == bool(return_point):
        raise click.UsageError("Give either --target-time or --return-point.")
    if return_point:
        match = [p for p in points if p["name"] == return_point]
        if not match:
            raise click.UsageError(f"Unknown return point '{return_point}'.")
        return None, return_point, match[-1]["tli"]
    if target_timeline is not None and target_timeline < 1:
        raise click.UsageError("--target-timeline must be positive.")
    return target_time, None, target_timeline


def load_segments(config, since=None, until=None):
    base = timeline_dir(config)
    out = []
    for path in sorted((base / "segments").glob("*.json")):
        rec = _read_json(path)
        if not rec or not rec.get("to"):
            continue
        if since and rec["to"] < since:
            continue
        if until and rec["from"] > until:
            continue
        out.append(rec)
    return out


def describe(tables, models, show_system=False):
    parts = []
    for name, v in sorted(tables.items()):
        if is_system_table(name) and not show_system:
            continue
        bits = list(v["ddl"])
        for k, label in (
            ("insert", "neu"),
            ("update", "geändert"),
            ("delete", "gelöscht"),
        ):
            if v[k]:
                bits.append(f"{v[k]} {label}")
        parts.append(f"{table_label(name, models)}: {', '.join(bits)}")
    hidden = sum(1 for n in tables if is_system_table(n))
    if hidden and not show_system:
        parts.append(f"Systemaktivität ({hidden} Tabellen)")
    return "; ".join(parts)


# --------------------------------------------------------------------------- #
# CLI                                                                          #
# --------------------------------------------------------------------------- #


def _register():
    from .lib_pgbackrest import pgbackrest, _ensure_pgbackrest
    from .cli import pass_config

    def _enabled(config):
        return str(getattr(config, "pgbr_timeline", "0")).strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )

    @pgbackrest.group(
        name="timeline",
        help="Change statistics per archived WAL segment (counts only).",
    )
    def timeline():
        pass

    @timeline.command(
        name="update",
        help="Analyse newly archived WAL segments. Run from cron.",
    )
    @click.option(
        "--max-segments",
        type=int,
        default=None,
        help="segments per run (default PGBR_TIMELINE_MAX_SEGMENTS)",
    )
    @pass_config
    def timeline_update(config, max_segments):
        if not _enabled(config):
            # The cron entry is cleared when off (__after_settings), so this
            # is a manual call: say why nothing happens.
            click.echo("PGBR_TIMELINE is off - nothing to do.")
            return
        _ensure_pgbackrest(config)
        limit = max_segments or int(
            getattr(config, "pgbr_timeline_max_segments", None) or 32
        )
        run_update(config, limit)

    @timeline.command(name="show", help="Show the statistics per WAL segment.")
    @click.option("--since", default=None, help="UTC, e.g. 2026-11-30 08:00")
    @click.option("--until", default=None, help="UTC")
    @click.option(
        "--segment", default=None, help="one segment, per transaction"
    )
    @click.option(
        "--system", "show_system", is_flag=True, help="show system activity"
    )
    @click.option("--json", "as_json", is_flag=True, help="machine readable")
    @pass_config
    def timeline_show(config, since, until, segment, show_system, as_json):
        base = timeline_dir(config)
        state = _read_json(base / "state.json")
        models = _read_json(base / "models.json", {})
        segs = load_segments(config, since, until)
        if segment:
            segs = [s for s in segs if s["segment"] == segment]
        if as_json:
            click.echo(
                json.dumps(
                    {
                        "enabled": _enabled(config),
                        "started_at": (state or {}).get("started_at"),
                        "first_segment": (state or {}).get("first_segment"),
                        "updated_at": (state or {}).get("updated_at"),
                        "gaps": (state or {}).get("gaps", []),
                        "return_points": return_points(config),
                        "models": models,
                        "system_prefixes": list(SYSTEM_PREFIXES),
                        "segments": (
                            segs
                            if segment
                            else [
                                {k: v for k, v in s.items() if k != "events"}
                                for s in segs
                            ]
                        ),
                    },
                    indent=1,
                    sort_keys=True,
                )
            )
            return
        if not state:
            click.echo(
                "No statistics yet. Set PGBR_TIMELINE=1; they start with the next segment."
            )
            return
        for s in segs:
            click.secho(
                f"{s['segment']}  {s['from']} – {s['to']}  "
                f"{s['transactions']} Transaktionen",
                bold=True,
            )
            if segment:
                for ev in s["events"]:
                    if ev["system"] and not show_system:
                        continue
                    click.echo(
                        f"  {ev['time']}  {describe(ev['tables'], models, show_system)}"
                    )
            else:
                click.echo(f"  {describe(s['tables'], models, show_system)}")

    @timeline.command(
        name="jump",
        help=(
            "Point-in-time jump: set a return point first, then restore to the "
            "target. DESTRUCTIVE: every change after the target is gone from "
            "the database; the return point brings it back."
        ),
    )
    @click.option(
        "--target-time", default=None, help='e.g. "2026-11-30 14:25:00+00"'
    )
    @click.option(
        "--return-point",
        default=None,
        help="undo a jump: name from `show --json`",
    )
    @click.option(
        "--target-timeline",
        type=int,
        default=None,
        help="timeline of the target (first 8 hex digits of its segment)",
    )
    @pass_config
    @click.pass_context
    def timeline_jump(ctx, config, target_time, return_point, target_timeline):
        from .lib_pgbackrest import _parse_target_time, _perform_restore

        _ensure_pgbackrest(config)
        target_time, target_name, target_timeline = jump_arguments(
            return_points(config), target_time, return_point, target_timeline
        )
        if target_time:
            target_time = _parse_target_time(target_time)
        if not config.force:
            click.confirm(
                f"Jump the database back to {target_time or target_name}?",
                abort=True,
            )
        try:
            point = set_return_point(config, target_time or target_name)
        except Exception as ex:  # noqa: BLE001
            # No jump without a way back.
            raise click.ClickException(
                f"Could not set a return point ({ex}); nothing was restored."
            ) from ex
        click.echo(
            f"pgBackRest return point set: {point['name']} timeline {point['tli']}"
        )
        config.force = True
        _perform_restore(
            ctx,
            config,
            None,
            target_time,
            target_name,
            target_timeline=target_timeline,
        )


_register()
