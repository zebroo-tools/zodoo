import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import arrow
import inquirer
import click

from .cli import cli, pass_config, Commands
from .lib_clickhelpers import AliasedGroup
from .tools import abort
from .tools import __dc
from .tools import __dcexec
from .tools import __get_cmd


def _stanza(config):
    """The stanza name = one postgres cluster in the repository.

    Defaults to the project name rather than a fixed "odoo": on a shared repo
    host every instance's backups live under the stanza name, so a constant
    would make two projects write into each other's history.

    The default in default.settings is the literal string "$PROJECT_NAME".
    Settings values are not expanded recursively - only the compose files get
    variable substitution - so it arrives here unexpanded and has to be
    resolved rather than used as a stanza called "$PROJECT_NAME".
    """
    raw = (getattr(config, "pgbr_stanza", None) or config.project_name).strip()
    for placeholder in ("${PROJECT_NAME}", "$PROJECT_NAME"):
        raw = raw.replace(placeholder, config.project_name)
    return raw.strip()


@cli.group(
    cls=AliasedGroup,
    help="pgBackRest base backups, WAL archive and point-in-time recovery.",
)
@pass_config
def pgbackrest(config):
    pass


def _ensure_pgbackrest(config):
    if not config.run_pgbackrest:
        abort(
            "pgBackRest is not enabled. Set RUN_PGBACKREST=1 (and on DEVMODE "
            "machines PGBR_FORCE_IN_DEVMODE=1), then "
            "`odoo reload && odoo up -d`."
        )


CERT_DIR_IM_CONTAINER = "/etc/pgbackrest/cert"
LOG_DIR_IM_CONTAINER = "/var/log/pgbackrest"
PGBR_UID = "999"


def _richte_zertifikate(config):
    """Den Zertifikatsordner dem pgbackrest-Benutzer zurueckgeben.

    Der entrypoint des Sidecars macht das - aber nur beim Start. Werden die
    Dateien danach neu geschrieben, gehoeren sie wieder dem Betriebsbenutzer
    (`odoo pgbackrest register` laeuft als der), und der Ordner steht auf 0700.
    pgbackrest laeuft als uid 999 und kommt dann nicht einmal hinein.

    Es meldet sich als

        [CryptoError] unable to set user-defined CA certificate location

    was nach einem kaputten Zertifikat aussieht und keines ist. Am 13.09.2026
    hat genau das eine Stunde gekostet: die Sicherungen liefen die ganze Zeit
    weiter (der archive_command im postgres-Container hat seine eigene Sicht),
    nur `info` und `check` waren blind - also ausgerechnet das, womit man
    nachsieht, ob noch gesichert wird.

    Deshalb wird es hier vor jedem Befehl gerichtet statt nur beim Start.
    Scheitert das, laeuft der Befehl trotzdem weiter: schlimmstenfalls
    erscheint dieselbe Meldung wie bisher.

    The log directory (bind mount of $HOST_RUN_DIR/pgbackrest.logs) gets the
    same treatment: a host-side chown cron handed it to the operating user on
    cicd-3dm, and pgbackrest (uid 999) silently stopped writing its log files
    ("unable to open log file ... Permission denied") for weeks while the
    archive kept running.
    """
    pruefe = (
        f"if [ -d {CERT_DIR_IM_CONTAINER} ] && "
        f'[ "$(stat -c %u {CERT_DIR_IM_CONTAINER})" != "{PGBR_UID}" ]; then '
        f"chown -R {PGBR_UID}:{PGBR_UID} {CERT_DIR_IM_CONTAINER} && "
        f"chmod 700 {CERT_DIR_IM_CONTAINER} && echo GERICHTET; fi; "
        f"if [ -d {LOG_DIR_IM_CONTAINER} ] && "
        f'[ -n "$(find {LOG_DIR_IM_CONTAINER} ! -user {PGBR_UID} -print -quit)" ]; then '
        f"chown -R {PGBR_UID}:{PGBR_UID} {LOG_DIR_IM_CONTAINER} && "
        f"echo LOGS_GERICHTET; fi; exit 0"
    )
    try:
        ergebnis = subprocess.run(
            __get_cmd(config)
            + ["exec", "-T", "--user", "0", "pgbackrest", "sh", "-c", pruefe],
            capture_output=True,
            encoding="utf-8",
            timeout=60,
        )
    except (subprocess.SubprocessError, OSError):
        return
    zeilen = (ergebnis.stdout or "").split()
    if "LOGS_GERICHTET" in zeilen:
        click.secho(
            "pgbackrest: the log directory no longer belonged to the "
            "pgbackrest user and was handed back.",
            fg="yellow",
        )
    if "GERICHTET" in zeilen:
        click.secho(
            "pgbackrest: der Zertifikatsordner gehoerte nicht mehr dem "
            "pgbackrest-Benutzer und wurde zurueckgegeben.",
            fg="yellow",
        )


def _pgbr(config, args, interactive=False):
    """Run pgbackrest inside the running sidecar.

    Non-interactive by default: pgbackrest never prompts, and the scheduled
    backups run from the TTY-less cronjobs daemon where an interactive exec
    fails with "the input device is not a TTY".

    gosu because pgbackrest refuses to run as root, and the container's
    pgbackrest user shares uid 999 with postgres so it can read PGDATA.
    """
    _ensure_pgbackrest(config)
    _richte_zertifikate(config)
    return __dcexec(
        config,
        [
            "pgbackrest",
            "gosu",
            "pgbackrest",
            "pgbackrest",
            "--stanza",
            _stanza(config),
        ]
        + args,
        interactive=interactive,
    )


def _pgbr_oneoff(config, args):
    """Run pgbackrest in a throwaway container, without starting postgres.

    Needed for restore: the database has to be down while its data directory is
    rewritten, but the sidecar `depends_on: postgres` and its entrypoint waits
    for the socket - so with postgres stopped there is nothing to exec into.
    `--no-deps` plus an overridden entrypoint gives a container that has the
    volumes and nothing else.
    """
    return __dc(
        config,
        [
            "run",
            "-T",
            "--rm",
            "--no-deps",
            "--entrypoint",
            "/usr/sbin/gosu",
            "pgbackrest",
            "pgbackrest",
            "pgbackrest",
            "--stanza",
            _stanza(config),
        ]
        + args,
    )


def _pgbr_capture(config, args):
    """Run pgbackrest in the sidecar and return stdout."""
    _richte_zertifikate(config)
    cmd = (
        __get_cmd(config)
        + [
            "exec",
            "-T",
            "pgbackrest",
            "gosu",
            "pgbackrest",
            "pgbackrest",
            "--stanza",
            _stanza(config),
        ]
        + args
    )
    return subprocess.check_output(cmd, encoding="utf-8")


# --------------------------------------------------------------------------- #
# backup                                                                       #
# --------------------------------------------------------------------------- #


@pgbackrest.command(
    name="backup",
    help=(
        "Take a backup now. --type full is a complete copy, diff holds "
        "everything changed since the last full, incr everything since the "
        "last backup of any type. The scheduled jobs run the same command."
    ),
)
@click.option(
    "--type",
    "backup_type",
    type=click.Choice(["full", "diff", "incr"]),
    default="incr",
    help="Backup type (default: incr).",
)
@pass_config
def pgbackrest_backup(config, backup_type):
    # Wired into the shared cronjobs daemon, so this runs on EVERY project.
    # On projects without pgbackrest it has to be a quiet no-op rather than an
    # abort, otherwise every other project logs a cron error every night.
    if not config.run_pgbackrest:
        click.secho(
            "pgBackRest is not enabled (RUN_PGBACKREST=0); skipping backup.",
            fg="yellow",
        )
        return
    # expire runs as part of backup, so retention is applied on every run and
    # cannot be forgotten - which is exactly how the dump directory grew to
    # 3.4 TB with a cleanup job that was defined but never scheduled.
    _pgbr(config, ["--type", backup_type, "backup"])


@pgbackrest.command(
    name="info",
    help="Show the repository: stanzas, backups, sizes and the WAL range.",
)
@pass_config
def pgbackrest_info(config):
    _pgbr(config, ["info"])


@pgbackrest.command(
    name="check",
    help=(
        "Verify the whole path: the repository is reachable, the "
        "archive_command works, and a freshly switched WAL segment really "
        "arrives. This is the command that tells you whether the backups are "
        "worth anything."
    ),
)
@click.option(
    "--record",
    is_flag=True,
    help=(
        "also write the outcome to <run>/pgbackrest-check.json, which "
        "`odoo backup-metrics` turns into a metric. That is how a broken "
        "archive path becomes visible without anybody running a command."
    ),
)
@pass_config
def pgbackrest_check(config, record):
    fehler = None
    try:
        _check_versions_match(config)
        _pgbr(config, ["check"])
    except Exception as ex:  # noqa: BLE001
        fehler = f"{type(ex).__name__}: {ex}"[-500:]
    if record:
        _record_check(config, fehler)
        _full_backup_after_drop(config)
    if fehler:
        # Weiterreichen, damit der Zeitplan den Fehlschlag ebenfalls meldet -
        # die abgelegte Datei ersetzt die Meldung nicht, sie ergaenzt sie.
        abort(f"pgbackrest check fehlgeschlagen: {fehler}")


def _record_check(config, fehler):
    """Das Ergebnis des Checks dorthin legen, wo die Kennzahlen es finden.

    Bewusst mit Zeitpunkt: laeuft der Check nicht mehr, altert der Wert und
    faellt auf. Ein blosses ok/nicht-ok stuende sonst fuer immer auf seinem
    letzten Stand - und ein Check, der seit Wochen nicht lief, saehe aus wie
    einer, der eben erst bestanden hat.
    """
    run_dir = config.dirs.get("run")
    if not run_dir:
        return
    ziel = Path(run_dir) / "pgbackrest-check.json"
    daten = {"ok": fehler is None, "at": int(time.time())}
    if fehler:
        daten["error"] = fehler
    neben = ziel.with_suffix(".json.neu")
    neben.write_text(json.dumps(daten, indent=1, sort_keys=True) + "\n")
    neben.chmod(0o644)
    os.replace(neben, ziel)


def _full_backup_after_drop(config):
    """Nach einem WAL-Verwurf sofort eine neue Vollsicherung anstossen.

    **Warum automatisch.** Ueberschreitet der Spool `archive-push-queue-max`,
    wirft pgbackrest die GANZE Warteschlange weg und meldet postgres Erfolg.
    Ab da ist keine Wiederherstellung auf einen Zeitpunkt mehr moeglich - und
    sie bleibt unmoeglich, bis eine neue BASIS existiert. Der Schaden waechst
    also mit jeder Stunde, in der niemand hinsieht, und der naechste geplante
    Volllauf ist im schlechtesten Fall sechs Tage entfernt.

    **Zwei Bedingungen, ohne die das schadet:**

    1. Es geht um den ANSTIEG des Zaehlers, nicht um seinen Stand. Sonst liefe
       nach jedem stuendlichen Check eine neue Vollsicherung, solange der
       Zaehler ueber Null steht.
    2. Der Spool muss LEER sein. Steht die Archivierung noch, macht eine
       Vollsicherung die Warteschlange laenger und provoziert den naechsten
       Verwurf - erst wenn der Weg wieder traegt, hat eine neue Basis Bestand.
       In dem Fall wird der Zaehler bewusst NICHT quittiert, damit der naechste
       Lauf es erneut versucht.

    Der Zaehler kommt aus dem Logfile und faellt bei dessen Rotation zurueck;
    ein Ruecksetzer ist deshalb kein Anstieg und loest nichts aus.
    """
    run_dir = config.dirs.get("run")
    if not run_dir:
        return
    from .lib_backup_metrics import _spool_and_dropped

    warteschlange, verworfen = _spool_and_dropped(config)
    if verworfen is None:
        return

    ziel = Path(run_dir) / "pgbackrest-verwurf.json"
    try:
        vorher = json.loads(ziel.read_text()).get("verworfen")
    except (OSError, ValueError, AttributeError):
        vorher = None

    def merken(gesichert):
        daten = {
            "verworfen": verworfen,
            "at": int(time.time()),
            "vollsicherung_angestossen": gesichert,
        }
        neben = ziel.with_suffix(".json.neu")
        neben.write_text(json.dumps(daten, indent=1, sort_keys=True) + "\n")
        neben.chmod(0o644)
        os.replace(neben, ziel)

    # Erster Lauf: nur merken. Ohne das gilt ein Altbestand im Log als
    # frischer Anstieg und es liefe sofort eine unnoetige Vollsicherung.
    if vorher is None or verworfen <= vorher:
        merken(False)
        return

    click.secho(
        f"WAL VERWORFEN: der Zaehler ist von {vorher} auf {verworfen} "
        "gestiegen. Die WAL-Kette ist unterbrochen - bis eine neue "
        "Basissicherung steht, ist keine Wiederherstellung auf einen Zeitpunkt "
        "moeglich.",
        fg="red",
    )
    if warteschlange:
        click.secho(
            f"Noch {warteschlange} Segment(e) im Spool: die Archivierung "
            "traegt noch nicht. Die Vollsicherung wartet auf den naechsten "
            "Lauf - jetzt wuerde sie die Warteschlange nur verlaengern.",
            fg="yellow",
        )
        return

    click.secho(
        "Starte eine Vollsicherung, um die Kette neu zu setzen.", fg="yellow"
    )
    try:
        _pgbr(config, ["--type", "full", "backup"])
    except (
        Exception
    ) as ex:  # noqa: BLE001 - der naechste Lauf versucht es erneut
        click.secho(
            f"Vollsicherung nach dem Verwurf fehlgeschlagen: {ex}. Der Zaehler "
            "bleibt unquittiert, der naechste Check versucht es erneut.",
            fg="red",
        )
        return
    merken(True)


def _binary_version(config, service):
    """`pgbackrest version` as seen from one of our two containers.

    Not via _pgbr_capture: that one always targets the sidecar and adds a
    --stanza, and the point here is to ask each container separately.
    """
    cmd = __get_cmd(config) + [
        "exec",
        "-T",
        service,
        "pgbackrest",
        "version",
    ]
    try:
        raw = subprocess.check_output(
            cmd, encoding="utf-8", stderr=subprocess.DEVNULL
        )
    except (subprocess.CalledProcessError, OSError):
        return None
    m = re.search(r"pgBackRest\s+([0-9][0-9.]*)", raw)
    return m.group(1) if m else None


def _check_versions_match(config):
    """The sidecar and postgres must carry the SAME pgbackrest.

    pgbackrest speaks a versioned protocol and refuses to talk across a
    mismatch - archiving and backups stop with

        [ProtocolError] expected value '2.59' for greeting key 'version'
                        but got '2.50'

    The two binaries are installed into two different images from two
    different base distributions, so they can drift apart the moment one is
    rebuilt and the other is not. Saying it here, in the command whose whole
    job is "are the backups worth anything", beats discovering it at 2 a.m.

    Only a warning: a mismatch between OUR two containers is usually harmless
    for a local repository, and pgbackrest itself refuses clearly where it is
    not. What this catches is the silent half - the rebuild nobody redid.
    """
    sidecar = _binary_version(config, "pgbackrest")
    pg = _binary_version(config, "postgres")
    if sidecar and pg and sidecar != pg:
        click.secho(
            f"pgbackrest versions differ: sidecar {sidecar}, postgres {pg}.\n"
            "  -> `odoo reload && odoo build postgres pgbackrest`.\n"
            "Both images pin PGBR_VERSION; one of them was not rebuilt after "
            "it changed.",
            fg="red",
        )
    elif sidecar:
        click.secho(f"pgbackrest {sidecar} (sidecar and postgres agree)")


@pgbackrest.command(
    name="expire",
    help=(
        "Apply the retention policy now. Normally unnecessary - every backup "
        "expires as its final step - but useful right after changing the "
        "retention settings."
    ),
)
@pass_config
def pgbackrest_expire(config):
    _pgbr(config, ["expire"])


@pgbackrest.command(
    name="stanza-create",
    help="Create the stanza in the repository (the entrypoint does this too).",
)
@pass_config
def pgbackrest_stanza_create(config):
    _pgbr(config, ["stanza-create"])


@pgbackrest.command(
    name="stanza-upgrade",
    help="Tell the repository about a new postgres major version.",
)
@pass_config
def pgbackrest_stanza_upgrade(config):
    _pgbr(config, ["stanza-upgrade"])


@pgbackrest.command(
    name="switch-wal",
    help="Force a WAL switch so the archiving path is exercised end to end.",
)
@pass_config
def pgbackrest_switch_wal(config):
    from .tools import _execute_sql

    _ensure_pgbackrest(config)
    _execute_sql(
        config.get_odoo_conn().clone(dbname="postgres"),
        "SELECT pg_switch_wal()",
    )
    # check waits for the segment to actually land in the repository, so this
    # proves the path rather than just asking postgres to rotate a file.
    _pgbr(config, ["check"])


# --------------------------------------------------------------------------- #
# restore                                                                      #
# --------------------------------------------------------------------------- #


@pgbackrest.command(
    name="restore",
    help=(
        "Restore postgres from the repository. Without a target this restores "
        "the chosen backup; with --target-time or --target-name it replays WAL "
        "up to that point and promotes. DESTRUCTIVE: overwrites the postgres "
        "data directory."
    ),
)
@click.argument("backup_label", required=False, default=None)
@click.option(
    "--target-time",
    "target_time",
    default=None,
    help='Point-in-time target, e.g. "2026-05-31 14:25:00".',
)
@click.option(
    "--target-name",
    "target_name",
    default=None,
    help="Named restore point (SELECT pg_create_restore_point('name')).",
)
@click.option(
    "--keep-previous",
    is_flag=True,
    default=False,
    help=(
        "Move the current data directory aside instead of overwriting it, so "
        "the pre-restore state can be rolled back to. Costs a second full copy "
        "of the database on disk."
    ),
)
@click.option(
    "--no-delta",
    is_flag=True,
    default=False,
    help=(
        "Restore every file instead of only those that differ. Slower, but the "
        "right choice when the existing data directory is suspected corrupt."
    ),
)
@pass_config
@click.pass_context
def pgbackrest_restore(
    ctx,
    config,
    backup_label,
    target_time,
    target_name,
    keep_previous,
    no_delta,
):
    _ensure_pgbackrest(config)
    if not config.run_postgres:
        abort("Restore requires a zodoo-managed postgres (RUN_POSTGRES=1).")
    if target_time and target_name:
        abort("Use either --target-time or --target-name, not both.")

    if (
        not backup_label
        and not target_time
        and not target_name
        and sys.stdin.isatty()
    ):
        backup_label, target_time, target_name = _interactive_select_target(
            config
        )

    if target_time:
        target_time = _parse_target_time(target_time)

    if target_name and not backup_label:
        mark = _find_mark(config, target_name)
        if mark and mark.get("backup_label"):
            # Without it pgbackrest starts from the newest backup, which for
            # an older mark lies after the restore point - recovery would
            # then never reach it.
            backup_label = mark["backup_label"]

    _perform_restore(
        ctx,
        config,
        backup_label,
        target_time,
        target_name,
        keep_previous,
        no_delta,
    )


def _perform_restore(
    ctx,
    config,
    backup_label,
    target_time,
    target_name,
    keep_previous=False,
    no_delta=False,
    target_timeline=None,
):
    target = target_time or target_name
    what = f"backup '{backup_label}'" if backup_label else "the latest backup"
    if target:
        what += f" with point-in-time recovery to '{target}'"

    if not config.force:
        click.secho(
            f"This will STOP postgres and OVERWRITE its data directory with "
            f"{what}.",
            fg="red",
        )
        if target_name:
            mark = _filestore_mark_for(config, target_name)
            if mark:
                click.secho(
                    f"The filestore is rewound as well, from {mark}.",
                    fg="yellow",
                )
            else:
                click.secho(
                    f"There is no filestore mark for '{target_name}': only "
                    "the database goes back, attachments stay as they are.",
                    fg="red",
                )
        if not keep_previous:
            # Worth saying out loud, because it differs from what the barman
            # path did: that one staged the recovery elsewhere and kept the old
            # data directory as a rollback. pgbackrest restores in place, which
            # is what makes --delta fast, but it means there is no way back.
            click.secho(
                "There will be NO rollback copy - the current data directory "
                "is overwritten in place. Use --keep-previous to preserve it "
                "(needs a second full copy of the database on disk).",
                fg="red",
            )
        click.confirm("Continue?", abort=True)

    data_mount = "/var/lib/postgresql/data"
    pgdata = f"{data_mount}/pgdata"

    # Postgres has to be down: pgbackrest refuses to restore over a running
    # cluster, and rightly so.
    Commands.invoke(ctx, "down")

    if keep_previous:
        prev = f"{data_mount}/pgdata.prev"
        click.secho(
            f"Preserving the current data directory as {prev} ...", fg="yellow"
        )
        try:
            __dc(
                config,
                [
                    "run",
                    "-T",
                    "--rm",
                    "--no-deps",
                    "--entrypoint",
                    "/bin/bash",
                    "postgres",
                    "-c",
                    f"set -e\nrm -Rf '{prev}'\n"
                    f"if [ -e '{pgdata}' ]; then cp -a '{pgdata}' '{prev}'; fi\n",
                ],
            )
        except subprocess.CalledProcessError:
            abort(
                "Could not preserve the current data directory. Nothing was "
                "restored - the database is unchanged."
            )

    # A stale postmaster.pid makes pgbackrest refuse the restore:
    #
    #   ERROR: [038]: unable to restore while PostgreSQL is running
    #   HINT: presence of 'postmaster.pid' ... indicates PostgreSQL is running
    #
    # and it is left behind routinely, not exceptionally: docker stops the
    # container with SIGTERM, which postgres reads as a SMART shutdown - wait
    # for every client to disconnect. That outlives compose's stop timeout,
    # the container is killed, and the pid file survives.
    #
    # Safe to remove here because the cluster is provably down: the containers
    # were just removed, and this runs in a throwaway container of its own.
    try:
        __dc(
            config,
            [
                "run",
                "-T",
                "--rm",
                "--no-deps",
                "--entrypoint",
                "/bin/bash",
                "postgres",
                "-c",
                f"if [ -f '{pgdata}/postmaster.pid' ]; then\n"
                f"  echo 'Removing a stale postmaster.pid (postgres is down).'\n"
                f"  rm -f '{pgdata}/postmaster.pid'\n"
                f"fi\n",
            ],
        )
    except subprocess.CalledProcessError:
        # Not fatal on its own - if the file really is a problem the restore
        # below says so, with pgbackrest's own wording.
        pass

    args = ["restore"]
    if not no_delta:
        # Only fetch files whose checksum differs from what is already there.
        # On a machine that still has its data directory this turns a restore
        # from "copy the whole database" into "copy what changed" - often
        # seconds instead of minutes.
        args.append("--delta")
    if backup_label:
        args += ["--set", backup_label]
    if target_time:
        args += ["--type", "time", "--target", target_time]
    elif target_name:
        args += ["--type", "name", "--target", target_name]
    if target and target_timeline:
        # Postgres follows the latest timeline by default. A point on an older
        # branch - the state before an earlier point-in-time jump - is only
        # reachable when the timeline is named.
        args += ["--target-timeline", str(int(target_timeline))]
    if target:
        # Without this postgres would stop at the target and sit there in
        # perpetual read-only recovery (recovery_target_action defaults to
        # 'pause') - which looks like a hung restore.
        args += ["--target-action", "promote"]

    click.secho("Running pgbackrest restore ...", fg="yellow")
    try:
        _pgbr_oneoff(config, args)
    except subprocess.CalledProcessError as ex:
        abort(
            f"pgbackrest restore failed ({ex}). Check "
            "`odoo pgbackrest info` and the log in "
            "$HOST_RUN_DIR/pgbackrest.logs."
        )

    if target_name:
        # Odoo is still down here, and the database restore went through -
        # the one moment the filestore can be swapped without anybody
        # writing to it.
        rewound = _rewind_filestore(config, target_name)
        if _find_mark(config, target_name):
            if rewound:
                _remark_filestore(config, target_name)
            for dropped in drop_marks_after(config, target_name):
                click.secho(
                    f"Mark '{dropped}' was set after '{target_name}' and can "
                    "no longer be reached - removed.",
                    fg="yellow",
                )

    # pgbackrest writes recovery.signal and the restore_command into
    # postgresql.auto.conf itself, so unlike the barman path there is nothing
    # to rewrite here - postgres boots straight into archive recovery and
    # fetches the WAL it needs from the repository.
    click.secho(
        "Starting postgres; it replays WAL from the archive"
        + (" and promotes at the target." if target else "."),
        fg="yellow",
    )
    Commands.invoke(
        ctx, "up", daemon=True, machines=["postgres"], allow_build=True
    )
    if _wait_until_promoted(config):
        click.secho(
            "Postgres finished recovery. Bringing the rest of the stack up.",
            fg="green",
        )
    else:
        click.secho(
            "Postgres is still in recovery after the timeout; bringing the "
            "stack up anyway - check `odoo logs postgres`.",
            fg="red",
        )
    Commands.invoke(ctx, "up", daemon=True, allow_build=True)

    click.secho(
        "Restore done. The timeline changed, so take a fresh full backup:\n"
        "  odoo pgbackrest backup --type full",
        fg="green",
    )


def _wait_until_promoted(config, timeout=600):
    """Poll until postgres has left recovery.

    The timeout is generous on purpose: replay is single-threaded, and a target
    far from the base backup can take considerably longer than the restore
    itself did.
    """
    from .tools import _execute_sql

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            row = _execute_sql(
                config.get_odoo_conn().clone(dbname="postgres"),
                "SELECT pg_is_in_recovery()",
                fetchone=True,
            )
            if row is not None and not row[0]:
                return True
        except Exception:  # noqa: BLE001 - postgres may be mid-restart
            pass
        time.sleep(3)
    return False


# --------------------------------------------------------------------------- #
# target selection                                                             #
# --------------------------------------------------------------------------- #


def _list_backups(config):
    """Return [(label, backup_label, stop_time)] newest first.

    Read from `info --output=json` rather than by scraping the text output:
    the JSON carries the backup type and the timestamps as numbers, so the
    picker can show what a backup actually is instead of a parsed line.
    """
    rows = []
    try:
        out = _pgbr_capture(config, ["--output", "json", "info"])
    except subprocess.CalledProcessError:
        return rows
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return rows
    for stanza in data:
        for backup in stanza.get("backup", []):
            label = backup.get("label")
            if not label:
                continue
            btype = backup.get("type", "?")
            stop = backup.get("timestamp", {}).get("stop")
            when = (
                arrow.get(stop).to("local").format("YYYY-MM-DD HH:mm:ss")
                if stop
                else "?"
            )
            size = backup.get("info", {}).get("repository", {}).get("delta")
            size_txt = (
                f", {size / 1024 / 1024:.0f} MiB in repo" if size else ""
            )
            rows.append(
                (f"{when}  {btype:<4}  {label}{size_txt}", label, stop)
            )
    rows.sort(key=lambda r: r[2] or 0, reverse=True)
    return rows


_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_target_time(raw):
    """Parse a user-entered timestamp into what pgbackrest expects.

    Deliberately NOT a list of arrow formats tried in order. arrow matches a
    PREFIX, so "2026-08-25 18:57:24.353049+00" falls through every format with
    a time in it and is then happily matched by "YYYY-MM-DD" - yielding
    midnight, silently, and recovering the database to the wrong point. For a
    backup tool that is the worst possible failure: it succeeds.

    dateutil parses the whole string or raises, which is the property needed
    here. A date without a time is accepted as midnight because somebody who
    types a bare date means that; a timestamp is never truncated to it.
    """
    from dateutil import parser as _dateparser

    raw = (raw or "").strip()
    if not raw:
        abort("No timestamp given. Use e.g. 2026-05-31 14:25:00.")
    try:
        parsed = _dateparser.parse(raw)
    except (ValueError, OverflowError):
        abort(f"Invalid timestamp '{raw}'. Use e.g. 2026-05-31 14:25:00.")

    dt = arrow.get(parsed)
    if parsed.tzinfo is None:
        # A bare timestamp means local time - the same clock the operator read
        # the incident off.
        dt = arrow.get(parsed, tzinfo="local")

    if _DATE_ONLY.match(raw):
        click.secho(
            f"Recovering to {dt.format('YYYY-MM-DD HH:mm:ssZZ')} "
            "(midnight - no time of day was given).",
            fg="yellow",
        )

    if dt > arrow.now():
        abort(f"Timestamp '{raw}' is in the future - nothing to recover to.")
    # pgbackrest hands the target to postgres' recovery_target_time, which
    # wants an offset to be unambiguous across a DST boundary. Fractional
    # seconds are kept: a commit time from the change timeline names one
    # transaction, and cutting it to the full second recovers to before it.
    if dt.microsecond:
        return dt.format("YYYY-MM-DD HH:mm:ss.SSSSSSZZ")
    return dt.format("YYYY-MM-DD HH:mm:ssZZ")


def _parse_age(raw):
    """Turn an age like '30m' / '2h' / '1d' into an absolute target."""
    m = re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", (raw or "").lower())
    if not m:
        abort(f"Invalid age '{raw}'. Use e.g. 30m, 2h, 90s, 1d.")
    n, unit = int(m.group(1)), m.group(2)
    units = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}
    dt = arrow.now().shift(**{units[unit]: -n})
    click.secho(
        f"Age {n}{unit} -> recovery target {dt.format('YYYY-MM-DD HH:mm:ss')}",
        fg="cyan",
    )
    return dt.format("YYYY-MM-DD HH:mm:ssZZ")


def _interactive_select_target(config):
    """Interactive picker. Returns (backup_label, target_time, target_name)."""
    choices = [
        (f"Backup  {label}", ("backup", bid))
        for label, bid, _ in _list_backups(config)
    ]
    choices += [
        ("Point-in-Time: enter an absolute timestamp", ("time", None)),
        ("Age: enter how far back (e.g. 30m, 2h, 1d)", ("age", None)),
        ("Named restore point: enter a name", ("name", None)),
        ("Abort", ("abort", None)),
    ]
    answer = inquirer.prompt(
        [
            inquirer.List(
                "sel", "Restore the database to which point?", choices=choices
            )
        ]
    )
    if not answer:
        abort("Aborted.")
    kind, value = answer["sel"]
    if kind == "abort":
        abort("Aborted.")
    if kind == "backup":
        return value, None, None
    if kind == "time":
        return (
            None,
            _parse_target_time(
                click.prompt("Target timestamp (YYYY-MM-DD HH:MM:SS)")
            ),
            None,
        )
    if kind == "age":
        return (
            None,
            _parse_age(click.prompt("How far back? (e.g. 30m, 2h, 90s, 1d)")),
            None,
        )
    if kind == "name":
        raw = click.prompt("Restore point name").strip()
        if not raw:
            abort("Empty restore point name.")
        return None, None, raw
    abort("Aborted.")


Commands.register(pgbackrest_backup)
Commands.register(pgbackrest_restore)


# Top-level shortcut. A dedicated command rather than an alias of the subgroup
# command: re-registering keeps .name == "info", which breaks AliasedGroup's
# name-based tie-breaks and garbles its error messages.
@cli.command(
    name="pgbackrest-info",
    help="Show the pgBackRest repository (backups, sizes, WAL range).",
)
@pass_config
def pgbackrest_info_toplevel(config):
    _pgbr(config, ["info"])


# --------------------------------------------------------------------------- #
# Update guard: named restore point before `odoo update`, rollback on failure. #
# Called from lib_module.update().                                             #
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# verify - die Rueckspielprobe                                                 #
# --------------------------------------------------------------------------- #

# Derselbe Pfad, unter dem auch die echte Instanz ihr Datenverzeichnis sieht.
# Das ist der Kniff, der diese Probe einfach macht: die Konfiguration des
# Projekts stimmt dann unveraendert weiter, es liegt nur ein Wegwerf-Volume
# darunter statt der echten Platte.
VERIFY_PGDATA = "/var/lib/postgresql/data/pgdata"

# Wieviel Zeit die zurueckgespielte Instanz zum Hochfahren bekommt.
VERIFY_STARTUP_TIMEOUT = 300

# Wie alt die gepruefte Sicherung hoechstens sein darf (Sekunden ab ihrem
# Ende). "Laesst sich zurueckspielen" allein beweist nichts ueber den Stand:
# am 08.10.2026 bestand ein Bereich mit der Sicherung vom Vortag. Gesichert
# wird taeglich; 36 h lassen Luft fuer einen Spiegel, der beim Probelauf noch
# nicht durch ist, und fallen trotzdem auf, sobald eine Nacht ausbleibt.
# Je Bereich ueberschreibbar (Pruefstand: "max_backup_age" in stanzas).
VERIFY_MAX_BACKUP_AGE = 36 * 3600

# Wie lange das Zurueckspielen dauern darf. Ein grosser Bereich braucht
# laenger (powerhouse_cicd, ~26 GB: 1600-2700 s, im Oktober 2026 auch ueber
# 3600 s). Je Bereich ueberschreibbar (Pruefstand: "restore_timeout" in
# stanzas).
VERIFY_RESTORE_TIMEOUT = 3600

# Wie lange die Gegenstelle (Repo-Host per TLS) auf den naechsten Befehl
# wartet. Bei `verify` lesen die Worker, waehrend die Verbindung des
# Hauptprozesses ruht; dauert das laenger als der pgBackRest-Standard
# (1830 s), gibt der Repo-Host auf ("timeout after 1860000ms waiting for
# read", beim Pruefstand als "TLS error ... unexpected eof"). So brach die
# Bestandspruefung von powerhouse_cicd am 11. und 18.10.2026 ab. Unterhalb
# von REPO_VERIFY_TIMEOUT (docker-Aufruf von repo-verify), damit pgBackRest
# seinen eigenen Fehler meldet und nicht nur der Docker-Client abbricht.
# Muss groesser sein als db-timeout (Standard 1800 s), sonst verweigert
# pgBackRest den Start. Je Bereich ueberschreibbar (Pruefstand:
# "protocol_timeout" in stanzas).
VERIFY_PROTOCOL_TIMEOUT = 3 * 3600
VERIFY_DB_TIMEOUT = 1800

# How long `repo-verify` may read one area before the docker client gives up.
# Large areas on a slow store need more: in November 2026 one area on a NAS
# took 14003 s and then hit the former fixed 4 h. Overridable per area on the
# bench ("repo_verify_timeout" in stanzas). Keep it above protocol_timeout, so
# that pgBackRest reports its own error before the docker client aborts.
REPO_VERIFY_TIMEOUT = 4 * 3600

# Parallel pgBackRest processes of the bench (verify, restore probe). Behind a
# link with high latency the bench is bound by the number of requests in
# flight, not by bandwidth: in December 2026 one backup set on a NAS behind a
# VPN took 499 s with 4 processes and 164 s with 16, reading the same 440 MB.
# Overridable globally or per area on the bench ("process_max").
BENCH_PROCESS_MAX = 4

# Role the restore probe connects as (psql -U). The official postgres image
# creates "postgres"; a cluster initialised with POSTGRES_USER=<name> has only
# that role, and the probe would fail with 'role "postgres" does not exist'
# although the restore itself worked. Overridable per area on the bench
# ("db_user" in stanzas).
VERIFY_DB_USER = "postgres"

# Ab wann ein fremdes verify_*-Volume als liegengeblieben gilt. Juenger kann es
# die Probe sein, die gerade daneben laeuft (der Pruefstand faehrt zwei
# gleichzeitig; Budget 4 h plus Restore-Zeitlimit).
VERIFY_LEFTOVER_AGE = 12 * 3600

# Was Postgres beim Wiederherstellen mindestens so gross braucht wie auf der
# Quelle, sonst: "recovery aborted because of insufficient parameter settings".
# Links der Name in pg_controldata, rechts der Serverparameter.
VERIFY_MINIMUMS = {
    "max_connections": "max_connections",
    "max_worker_processes": "max_worker_processes",
    "max_wal_senders": "max_wal_senders",
    "max_prepared_xacts": "max_prepared_transactions",
    "max_locks_per_xact": "max_locks_per_transaction",
}


CIPHER_ENV = "PGBACKREST_REPO1_CIPHER_PASS"

_DOCKER_RUN_ENV = ContextVar("docker_run_env", default=None)


class VerifyFailed(Exception):
    """Ein Schritt der Probe ist gescheitert - mit Grund."""


def _compose_config(config):
    out = subprocess.check_output(
        __get_cmd(config) + ["config", "--format", "json"], encoding="utf-8"
    )
    return json.loads(out)


def _verify_repo_is_local(config):
    """Liegt das Repository auf dieser Maschine oder auf dem Backup-Server?

    Steht ein repo1-path in der Konfiguration, gehoert die Ablage diesem
    Verbund selbst - dann muss die Probe das Volume mitbekommen, sonst findet
    sie nichts. Steht dort ein repo1-host, ist die Ablage anderswo und wird
    ueber das Netz gelesen.
    """
    conf = Path(config.HOST_RUN_DIR) / "pgbackrest" / "pgbackrest.conf"
    try:
        zeilen = conf.read_text().splitlines()
    except OSError:
        return False
    return any(z.strip().startswith("repo1-path") for z in zeilen)


def _volume_targets(service):
    """Die Einhaengungen eines Dienstes als (Quelle, Ziel).

    `compose config` liefert je nach Version zwei Formen - die ausfuehrliche
    als Abbildung und die kurze als "quelle:ziel[:optionen]". Beide kommen
    vor, also werden beide gelesen. Wer nur eine kennt, findet auf der anderen
    Maschine nichts und meldet dann etwas Irrefuehrendes.
    """
    for vol in service.get("volumes", []) or []:
        if isinstance(vol, dict):
            quelle, ziel = vol.get("source"), vol.get("target")
        else:
            teile = str(vol).split(":")
            if len(teile) < 2:
                continue
            quelle, ziel = teile[0], teile[1]
        if quelle and ziel:
            yield quelle, ziel


def _repo_volume(config, sidecar):
    """Der WIRKLICHE Name des Repository-Volumes.

    Hier lauert eine Falle: `compose config` nennt bei benannten Volumes nur
    den kurzen Namen aus der Datei ('pgbackrest_data'), angelegt werden sie
    zur Laufzeit aber mit dem Projekt davor ('kunde_pgbackrest_data'). Wer den
    kurzen Namen an `docker run` weiterreicht, bekommt keinen Fehler, sondern
    ein frisch erzeugtes LEERES Volume - und die Probe meldet dann 'missing
    stanza path', als waere der Bestand kaputt.

    Deshalb wird zuerst der laufende Sidecar gefragt: was dort tatsaechlich
    eingehaengt ist, ist die Wahrheit. Nur wenn er nicht laeuft, wird der Name
    nach derselben Regel gebildet, die auch compose benutzt.
    """
    aus_container = _repo_volume_from_container(config)
    if aus_container:
        return aus_container

    for quelle, ziel in _volume_targets(sidecar):
        if ziel != "/var/lib/pgbackrest":
            continue
        if quelle.startswith("/") or quelle.startswith("."):
            return quelle  # eine Einhaengung aus dem Dateisystem, unveraendert
        vorsatz = f"{config.project_name}_"
        # Nicht doppelt voranstellen: je nach Version nennt compose den Namen
        # schon mit Projekt. Zweimal davor waere ein Volume, das es nicht gibt
        # - und das faellt wieder erst als "leerer Bestand" auf.
        if quelle.startswith(vorsatz):
            return quelle
        return vorsatz + quelle
    return None


def _repo_volume_from_container(config):
    try:
        cid = (
            subprocess.check_output(
                __get_cmd(config) + ["ps", "-aq", "pgbackrest"],
                encoding="utf-8",
            )
            .strip()
            .splitlines()
        )
        if not cid:
            return None
        roh = subprocess.check_output(
            ["docker", "inspect", cid[0], "--format", "{{json .Mounts}}"],
            encoding="utf-8",
        )
    except (subprocess.CalledProcessError, OSError):
        return None
    try:
        for m in json.loads(roh):
            if m.get("Destination") == "/var/lib/pgbackrest":
                return m.get("Name") or m.get("Source")
    except ValueError:
        return None
    return None


def _verify_mounts(config):
    """Die Einhaengungen der Probe - und vor allem: welche NICHT.

    Bewusst NICHT dabei ist das Datenvolume des Projekts. Nicht, weil wir
    aufpassen wuerden, nichts hineinzuschreiben, sondern damit es gar nicht
    erreichbar ist: was nicht eingehaengt ist, kann auch ein Fehler in diesem
    Code nicht ueberschreiben. Eine Probe, die im Zweifel die Produktion
    plaettet, waere schlimmer als gar keine.

    Das Repository wird, wenn es lokal liegt, NUR LESEND eingehaengt. Eine
    Rueckspielprobe hat im Bestand nichts zu schreiben.
    """
    services = _compose_config(config).get("services", {})
    sidecar = services.get("pgbackrest") or {}

    run_pgbr = Path(config.HOST_RUN_DIR) / "pgbackrest"
    mounts = [f"{run_pgbr}:/etc/pgbackrest:ro"]

    repo = _repo_volume(config, sidecar)
    if repo:
        mounts.append(f"{repo}:/var/lib/pgbackrest:ro")

    if _verify_repo_is_local(config) and len(mounts) == 1:
        # Lieber hier klar scheitern als pgbackrest gleich "missing stanza
        # path" sagen lassen - das klingt nach einem kaputten Bestand und
        # schickt den Suchenden ins Repository, obwohl nur die Einhaengung
        # fehlt.
        raise VerifyFailed(
            "das Repository liegt lokal, aber sein Volume ist in der "
            "compose-Konfiguration nicht zu finden - ohne das kann die Probe "
            "den Bestand nicht lesen"
        )
    return mounts


def _verify_images(config):
    """Die Abbilder, mit denen die Probe arbeitet.

    `compose config` fuehrt bei GEBAUTEN Diensten kein `image` - es steht dort
    nur ein `build`. Compose vergibt dann selbst den Namen
    <projekt>-<dienst>, und genau der wird hier hilfsweise gebildet. Ohne das
    landet ein None in der docker-Zeile, und der Fehler taucht erst tief in
    subprocess auf, wo ihn niemand mehr zuordnet.
    """
    services = _compose_config(config).get("services", {})
    fehlend = [n for n in ("pgbackrest", "postgres") if n not in services]
    if fehlend:
        raise VerifyFailed(
            "diesem Projekt fehlen die Dienste " + ", ".join(fehlend)
        )
    return tuple(
        services[dienst].get("image") or f"{config.project_name}-{dienst}"
        for dienst in ("pgbackrest", "postgres")
    )


def _verify_cipher_env(config):
    """The repository passphrase as the sidecar gets it, or {}.

    It is deliberately not in pgbackrest.conf but only in the environment of
    the services that need it (see _inject_passphrase in
    pgbackrest/__after_compose.py). The restore drill starts containers of its
    own, so it has to hand the passphrase on - otherwise pgbackrest cannot
    read an encrypted repository.
    """
    services = _compose_config(config).get("services", {})
    environment = (services.get("pgbackrest") or {}).get("environment") or {}
    passphrase = environment.get(CIPHER_ENV)
    if not passphrase:
        return {}
    # `compose config` prints a literal dollar as "$$"
    return {CIPHER_ENV: passphrase.replace("$$", "$")}


@contextmanager
def _docker_run_env(env):
    """Environment for the containers `_docker("run", ...)` starts meanwhile.

    Limited to the block on purpose: the verify bench uses the same `_docker`
    for areas with passphrases of their own, and an environment variable would
    override what their configuration says.
    """
    token = _DOCKER_RUN_ENV.set(env)
    try:
        yield
    finally:
        _DOCKER_RUN_ENV.reset(token)


def _docker(*args, timeout=1800, check=True):
    process_env = None
    run_env = _DOCKER_RUN_ENV.get()
    if run_env and args[0] == "run":
        # By name only: docker takes the value from its own environment, so it
        # does not show up in the process list.
        names = sum((["-e", name] for name in run_env), [])
        args = ("run", *names, *args[1:])
        process_env = {**os.environ, **run_env}
    out = subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=process_env,
    )
    if check and out.returncode != 0:
        raise VerifyFailed(
            f"{' '.join(args[:3])} ...: rc={out.returncode}\n"
            + (out.stderr or out.stdout).strip()[-2000:]
        )
    return out


def _pgbr_als_benutzer(image, run_user):
    """docker-Argumente, um pgbackrest als NICHT-root zu starten.

    Zwei Wege, weil es zwei Abbilder gibt und beide recht haben:

      * Im Abbild eines Projekts gibt es gosu und einen Benutzer namens
        pgbackrest - so ruft der Sidecar es auch sonst auf.
      * Im Abbild des Pruefstands (auf postgres:17 aufgesetzt) gibt es kein
        gosu; dort wird die Kennung direkt gesetzt, und sie ist dieselbe wie
        die von postgres.

    Als root darf es in keinem Fall laufen: pgbackrest lehnt das ab, und zwar
    zu Recht - es wuerde Dateien anlegen, an die der spaetere Postgres nicht
    mehr herankommt.
    """
    if run_user:
        return ["--user", run_user, "--entrypoint", "pgbackrest", image]
    return [
        "--entrypoint",
        "/usr/sbin/gosu",
        image,
        "pgbackrest",
        "pgbackrest",
    ]


def _verify_latest_backup(config, stanza, image, mounts, run_user=None):
    out = _docker(
        "run",
        "--rm",
        *sum((["-v", m] for m in mounts), []),
        *_pgbr_als_benutzer(image, run_user),
        "--stanza",
        stanza,
        "info",
        "--output=json",
        timeout=300,
    )
    try:
        daten = json.loads(out.stdout)
    except ValueError as ex:
        raise VerifyFailed(f"info lieferte kein JSON: {ex}") from ex
    if not daten:
        raise VerifyFailed(f"das Repository kennt die Stanza '{stanza}' nicht")

    # Zwischen "leer" und "unlesbar" unterscheiden. Beides sieht in der Ausgabe
    # gleich aus - null Sicherungen - hat aber voellig verschiedene Ursachen:
    # das eine ist eine Instanz, die noch nie gesichert hat, das andere eine
    # falsche Passphrase oder ein beschaedigtes Repository. Wer beides "keine
    # Sicherung" nennt, schickt den Suchenden in die falsche Richtung.
    status = daten[0].get("status") or {}
    code = status.get("code")
    if code == 1:
        # Der Bestand ist erreichbar, diese Stanza aber nicht darin. Das ist
        # etwas anderes als "nicht lesbar" und braucht eine andere Suche.
        raise VerifyFailed(
            f"im Repository gibt es keinen Bereich '{stanza}' "
            f"({status.get('message')}) - entweder wurde nie eine Stanza "
            "angelegt, oder es wird am falschen Ort gesucht"
        )
    if code not in (0, 2):
        raise VerifyFailed(
            f"das Repository ist nicht lesbar (Status {code}: "
            f"{status.get('message')}) - haeufigste Ursache: falsche "
            "Passphrase oder falsches Zertifikat"
        )
    if not daten[0].get("backup"):
        raise VerifyFailed(
            f"'{stanza}' ist angemeldet, hat aber nie gesichert"
        )
    letzte = daten[0]["backup"][-1]
    # Die Postgres-Hauptversion, mit der dieser Bestand angelegt wurde. Sie
    # steht im Repository selbst - sie muss weder mitgefuehrt noch geraten
    # werden. Gebraucht wird sie, weil ein Cluster nur unter SEINER
    # Hauptversion hochfaehrt: ein mit 16 angelegter Bestand scheitert unter
    # 17 mit "database files are incompatible with server". Am 13.09.2026 ist
    # genau daran die Probe fuer einen Bereich gescheitert, dessen Sicherung
    # in Ordnung war.
    #
    # Jede Sicherung verweist ueber database.id auf einen Eintrag in db; bei
    # einem Major-Upgrade stehen dort mehrere, und massgeblich ist der zur
    # geprueften Sicherung - nicht der neueste.
    db_id = (letzte.get("database") or {}).get("id")
    version = None
    for eintrag in daten[0].get("db") or []:
        if eintrag.get("id") == db_id:
            version = str(eintrag.get("version") or "").strip() or None
            break
    stop = (letzte.get("timestamp") or {}).get("stop")
    return letzte["label"], version, stop


def _verify_pg_image(umgebung, version, stanza):
    """Das Pruefabbild, das zur Hauptversion der SICHERUNG passt.

    Ohne `postgres_images` bleibt alles wie bisher: ein einziges Abbild fuer
    alles. Das genuegt, solange eine Instanz sich selbst prueft - dort laeuft
    per Definition die passende Version.

    Auf einem PRUEFSTAND stimmt das nicht mehr: er prueft fremde Bereiche, und
    die laufen auf verschiedenen Hauptversionen. Faehrt er alles unter seiner
    eigenen hoch, faellt jeder Bereich durch, der eine andere hat - und zwar
    mit einer Meldung ueber inkompatible Dateien, die wie ein Schaden an der
    Sicherung aussieht. Das ist der schlimmste Fall: ein Melder, der bei
    heilen Daten Alarm gibt, wird irgendwann weggeklickt.

    Fehlt das Abbild zu einer Version, ist das ausdruecklich KEIN bestandener
    Test und auch kein stiller Rueckfall auf irgendein anderes - der Bereich
    ist ungeprueft, und die Meldung sagt, was zu tun ist.
    """
    bilder = umgebung.get("postgres_images") or {}
    if not bilder:
        return umgebung["postgres_image"]
    if not version:
        raise VerifyFailed(
            f"zu '{stanza}' steht im Repository keine Postgres-Hauptversion; "
            "ohne sie laesst sich das passende Pruefabbild nicht waehlen"
        )
    bild = bilder.get(str(version))
    if not bild:
        raise VerifyFailed(
            f"'{stanza}' wurde mit PostgreSQL {version} gesichert, dafuer ist "
            "kein Pruefabbild hinterlegt (bekannt: "
            + (", ".join(sorted(bilder)) or "keines")
            + "). Ein Abbild dieser Hauptversion bauen und in der "
            "bench-config unter postgres_images eintragen - die Sicherung "
            "selbst ist davon unberuehrt."
        )
    return bild


def _verify_minimums(postgres_image, volume, mounts):
    """Die Mindestwerte der QUELLE aus dem zurueckgespielten pg_control lesen.

    Warum nicht die zurueckgespielte postgresql.conf: zodoo reicht diese Werte
    als Startparameter (-c) an Postgres, sie stehen also gar nicht in der
    Datei. In pg_control stehen sie immer - dort hat Postgres selbst
    festgehalten, womit der Cluster lief. Ausgelesen statt geraten: zu klein
    laesst die Probe scheitern, zu gross verdeckt nichts, kostet aber Speicher.
    """
    out = _docker(
        "run",
        "--rm",
        "-v",
        f"{volume}:{VERIFY_PGDATA}",
        *sum((["-v", m] for m in mounts), []),
        "--user",
        "0",
        "--entrypoint",
        "pg_controldata",
        postgres_image,
        VERIFY_PGDATA,
        check=False,
        timeout=300,
    )
    werte = {}
    for zeile in (out.stdout or "").splitlines():
        if ":" not in zeile:
            continue
        links, rechts = zeile.split(":", 1)
        for feld, parameter in VERIFY_MINIMUMS.items():
            if feld in links and rechts.strip().isdigit():
                werte[parameter] = rechts.strip()
    return werte


def _verify_query(
    container, frage, db="postgres", timeout=180, user=VERIFY_DB_USER
):
    return _docker(
        "exec",
        container,
        "psql",
        "-U",
        user,
        "-d",
        db,
        "-tAc",
        frage,
        check=False,
        timeout=timeout,
    )


def _verify_read_user_data(container, user=VERIFY_DB_USER):
    """Die eigentliche Frage - und sie geht an NUTZDATEN, nicht an den Katalog.

    Ein Cluster, der hochfaehrt und erst beim ersten echten Lesen auf eine
    kaputte Seite laeuft, soll hier durchfallen. Deshalb die groesste Tabelle
    der groessten Datenbank: dort ist am meisten zu holen und am ehesten etwas
    kaputt.
    """
    db = _verify_query(
        container,
        "SELECT datname FROM pg_database WHERE datallowconn "
        "AND NOT datistemplate ORDER BY pg_database_size(oid) DESC LIMIT 1",
        user=user,
    ).stdout.strip()
    if not db:
        raise VerifyFailed(
            "in der zurueckgespielten Instanz ist keine Datenbank"
        )

    tabelle = _verify_query(
        container,
        "SELECT quote_ident(n.nspname)||'.'||quote_ident(c.relname) "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relkind = 'r' "
        "AND n.nspname NOT IN ('pg_catalog','information_schema') "
        "ORDER BY c.relpages DESC LIMIT 1",
        db=db,
        user=user,
    ).stdout.strip()
    if not tabelle:
        raise VerifyFailed(
            f"in '{db}' gibt es keine einzige Nutztabelle - die Sicherung ist "
            "zwar lesbar, aber leer"
        )

    out = _verify_query(
        container, f"SELECT count(*) FROM {tabelle}", db=db, user=user
    )
    if out.returncode != 0 or not out.stdout.strip().isdigit():
        raise VerifyFailed(
            f"{db}.{tabelle} laesst sich nicht lesen: "
            + (out.stderr or out.stdout).strip()[-800:]
        )
    return {"database": db, "table": tabelle, "rows": int(out.stdout.strip())}


def _verify_start_and_read(
    postgres_image, volume, mounts, container, user=VERIFY_DB_USER
):
    parameter = []
    for schluessel, wert in sorted(
        _verify_minimums(postgres_image, volume, mounts).items()
    ):
        parameter += ["-c", f"{schluessel}={wert}"]

    _docker(
        "run",
        "-d",
        "--name",
        container,
        "-v",
        f"{volume}:{VERIFY_PGDATA}",
        # Die Repo-Konfiguration muss AUCH hier hinein: Postgres holt sich
        # waehrend der Wiederherstellung die fehlenden WAL-Segmente selbst aus
        # dem Repository (archive-get). Damit prueft die Probe nicht nur die
        # Sicherungsdateien, sondern auch die Archivstrecke.
        *sum((["-v", m] for m in mounts), []),
        "-e",
        f"PGDATA={VERIFY_PGDATA}",
        "-e",
        "POSTGRES_HOST_AUTH_METHOD=trust",
        "--entrypoint",
        "docker-entrypoint.sh",
        postgres_image,
        "postgres",
        *parameter,
        timeout=300,
    )

    def protokoll():
        out = _docker(
            "logs", "--tail", "40", container, check=False, timeout=120
        )
        return ((out.stdout or "") + (out.stderr or "")).strip()[-1800:]

    ende = time.time() + VERIFY_STARTUP_TIMEOUT
    while time.time() < ende:
        zustand = _docker(
            "inspect",
            container,
            "--format",
            "{{.State.Status}}",
            check=False,
            timeout=120,
        ).stdout.strip()
        if zustand == "exited":
            # Nicht bis zum Zeitablauf warten - der Start ist gescheitert, und
            # das Protokoll sagt warum.
            raise VerifyFailed(
                "die zurueckgespielte Datenbank ist beim Start ausgestiegen:\n"
                + protokoll()
            )
        if (
            _verify_query(container, "SELECT 1", user=user).stdout.strip()
            == "1"
        ):
            return _verify_read_user_data(container, user=user)
        time.sleep(5)

    raise VerifyFailed(
        f"die zurueckgespielte Datenbank antwortet nach "
        f"{VERIFY_STARTUP_TIMEOUT}s nicht:\n" + protokoll()
    )


# Dockers Antworten auf `rm -f`, die nur heissen "ist schon weg bzw. wird gerade
# weggeraeumt". Beides ist kein Befund. "is not running" is docker's answer to
# `kill` on a container that already stopped - no finding either.
_CLEANUP_HARMLOS = (
    "No such container",
    "is already in progress",
    "is not running",
)

# Grace period for `docker stop` before docker sends SIGKILL itself.
CONTAINER_STOP_GRACE = 30


def _docker_attempt(fehler, *cmd, timeout=300):
    """Run a cleanup docker command; record a failure in `fehler`, never raise.

    Cleanup must not tip the result of a check - but it must not swallow
    what went wrong either.
    """
    try:
        return _docker(*cmd, check=False, timeout=timeout)
    except Exception as ex:  # noqa: BLE001 - cleanup tips nothing
        fehler.append(f"docker {' '.join(cmd)}: {type(ex).__name__}: {ex}")
        return None


def _docker_message(out):
    return (out.stderr or out.stdout or "").strip()


def _cleanup_findings(out):
    """Lines of a failed cleanup command that are more than "already gone"."""
    return [
        z
        for z in _docker_message(out).splitlines()
        if z.strip() and not any(h in z for h in _CLEANUP_HARMLOS)
    ]


def _stop_container(name):
    """Stop a container whose docker client was given up on.

    A timeout in _docker kills only the docker CLIENT; the container behind it
    keeps running and keeps its memory and I/O. So the container is stopped
    by name: `docker stop` first, `docker kill` if that does not work.
    Returns None or a note on what is still running.
    """
    fehler = []
    out = _docker_attempt(
        fehler,
        "stop",
        "-t",
        str(CONTAINER_STOP_GRACE),
        name,
        timeout=CONTAINER_STOP_GRACE + 60,
    )
    if out is not None and (not out.returncode or not _cleanup_findings(out)):
        return None
    out = _docker_attempt(fehler, "kill", name)
    if out is not None and (not out.returncode or not _cleanup_findings(out)):
        return None
    if out is not None:
        fehler.append(
            f"Container {name} nicht gestoppt: "
            + "\n".join(_cleanup_findings(out))
        )
    return "\n".join(fehler)[-1000:]


def _verify_cleanup(container, volume):
    """Container und Wegwerf-Volume der Probe entfernen.

    Zurueck kommt None oder ein Vermerk, was liegengeblieben ist. Das Ergebnis
    der Probe kippt das nicht - aber verschluckt werden darf es auch nicht:
    im Oktober 2026 haben stillschweigend liegengebliebene Volumes den
    Pruefstand vollgemacht.

    Ein Zeitablauf in _docker beendet nur den docker-CLIENT; der Container
    dahinter laeuft weiter und haelt das Volume. Deshalb werden vor dem Volume
    alle Container entfernt, die es noch eingehaengt haben - auch namenlose
    Hilfscontainer.
    """
    fehler = []
    out = _docker_attempt(fehler, "ps", "-aq", "--filter", f"volume={volume}")
    halter = []
    if out is not None and out.returncode:
        fehler.append(
            f"Container am Volume nicht ermittelbar: {_docker_message(out)}"
        )
    elif out is not None:
        halter = out.stdout.split()
    out = _docker_attempt(
        fehler, "rm", "-f", container, f"{container}-restore", *halter
    )
    if out is not None and out.returncode:
        # "No such container" fuer laengst entfernte Namen ist hier normal
        # (--rm, oder es kam gar nicht so weit) und kein Befund. Ebenso
        # "removal of container ... is already in progress": das --rm des
        # Containers raeumt gerade selbst auf. Bleibt dabei etwas haengen, zeigt
        # es spaetestens `volume rm` unten. Alles andere ist der eigentliche
        # Grund, warum das Volume gleich nicht weggeht.
        rest = _cleanup_findings(out)
        if rest:
            fehler.append("Container nicht entfernt: " + "\n".join(rest))
    out = _docker_attempt(fehler, "volume", "rm", "-f", volume)
    if out is not None and out.returncode:
        fehler.append(
            f"Volume {volume} nicht entfernt: " + _docker_message(out)
        )
    return "\n".join(fehler)[-1000:] or None


def _verify_leftovers(jetzt):
    """Alte verify_*-Volumes, die eine fruehere Probe hinterlassen hat.

    _verify_cleanup laeuft im `finally` - bei SIGKILL, OOM oder einem Neustart
    laeuft es nicht, und dann vermerkt auch niemand etwas. Deshalb sieht jede
    Probe vorher nach, ob noch etwas herumliegt, und meldet es, solange es da
    ist. Geloescht wird hier bewusst nichts: was ein Volume enthaelt, das
    niemand mehr zuordnen kann, entscheidet ein Mensch.
    """
    try:
        out = _docker(
            "volume",
            "ls",
            "-q",
            "--filter",
            "name=verify_",
            check=False,
            timeout=120,
        )
        namen = [
            n for n in (out.stdout or "").split() if n.startswith("verify_")
        ]
        if not namen:
            return []
        out = _docker(
            "volume",
            "inspect",
            "-f",
            "{{.Name}} {{.CreatedAt}}",
            *namen,
            check=False,
            timeout=120,
        )
    except Exception:  # noqa: BLE001 - die Probe selbst haengt nicht daran
        return []
    alt = []
    for zeile in (out.stdout or "").splitlines():
        name, _, angelegt = zeile.partition(" ")
        try:
            stamp = arrow.get(angelegt.strip()).int_timestamp
        except (arrow.parser.ParserError, ValueError, TypeError):
            continue
        if jetzt - stamp > VERIFY_LEFTOVER_AGE:
            alt.append(name)
    return sorted(alt)[:20]


def _probe(umgebung, stanza):
    """Der eigentliche Ablauf - unabhaengig davon, WOHER die Umgebung kommt.

    Genau hier liegt der Sinn dieser Trennung: die Probe eines Projekts an
    sich selbst und die Probe des Pruefstands an einem fremden Bereich sollen
    dasselbe TUN. Zwei Umsetzungen derselben Sache laufen frueher oder spaeter
    auseinander, und dann prueft der Pruefstand etwas anderes als das, was wir
    getestet haben.

    umgebung: {pgbackrest_image, postgres_image, mounts, run_user, bench}
    """
    kennung = uuid.uuid4().hex[:10]
    container = f"verify-{stanza}-{kennung}"
    volume = f"verify_{stanza}_{kennung}".replace("-", "_")
    begonnen = time.time()

    pgbr_image = umgebung["pgbackrest_image"]
    pg_image = umgebung["postgres_image"]
    mounts = umgebung["mounts"]
    run_user = umgebung.get("run_user")

    ergebnis = {
        "area": stanza,
        "bench": umgebung.get("bench") or socket.gethostname(),
        "checked_at": int(begonnen),
        # WELCHER Bestand geprueft wurde. Ohne das sehen die Nachweise aus
        # Erst- und Zweitbestand gleich aus, und die Ueberwachung nimmt je
        # Bereich den juengsten bestandenen - ein durchgefallener Zweitbestand
        # waere dann hinter dem bestandenen Erstbestand unsichtbar. Genau die
        # Sorte Luecke, wegen der es diese Probe ueberhaupt gibt.
        "store": umgebung.get("store") or "-",
    }
    reste = _verify_leftovers(int(begonnen))
    if reste:
        ergebnis["leftovers"] = reste
    try:
        ergebnis["backup"], db_version, stop = _verify_latest_backup(
            None, stanza, pgbr_image, mounts, run_user
        )
        if db_version:
            # Im Nachweis festhalten: sonst ist hinterher nicht erkennbar,
            # unter welcher Hauptversion geprueft wurde.
            ergebnis["pg_version"] = db_version
        # Vor dem Zurueckspielen: eine zu alte Sicherung faellt so oder so
        # durch, dafuer muss kein Cluster hochgefahren werden.
        if not stop:
            raise VerifyFailed(
                f"das Alter der Sicherung {ergebnis['backup']} ist nicht "
                "feststellbar (keine Stoppzeit im Repository)"
            )
        ergebnis["backup_stop"] = int(stop)
        ergebnis["backup_age"] = int(begonnen) - int(stop)
        hoechstens = umgebung.get("max_backup_age") or VERIFY_MAX_BACKUP_AGE
        if ergebnis["backup_age"] > hoechstens:
            raise VerifyFailed(
                f"die juengste Sicherung {ergebnis['backup']} ist zu alt: "
                f"{ergebnis['backup_age'] // 3600} h (erlaubt "
                f"{hoechstens // 3600} h) - entweder wurde nicht gesichert "
                "oder dieser Bestand wird nicht nachgefuehrt"
            )
        pg_image = _verify_pg_image(umgebung, db_version, stanza)

        _docker("volume", "create", volume, timeout=120)
        # Ein frisches Volume gehoert root; pgbackrest laeuft als jemand
        # anderes und verweigert sonst ("not owned by current user"). Zu
        # Recht: als root angelegte Dateien koennte der Postgres danach nicht
        # lesen.
        _docker(
            "run",
            "--rm",
            "-v",
            f"{volume}:{VERIFY_PGDATA}",
            "--user",
            "0",
            "--entrypoint",
            "chown",
            pgbr_image,
            "-R",
            # Numerisch, nicht "pgbackrest:pgbackrest": im Projektabbild ist
            # die GID 999 schon von systemd-journal belegt, eine Gruppe
            # pgbackrest gibt es dort nicht ("chown: invalid user"). Auf die
            # Kennung kommt es ohnehin an - dieselbe wie die von postgres.
            run_user or f"{PGBR_UID}:{PGBR_UID}",
            VERIFY_PGDATA,
            timeout=300,
        )
        # --type=immediate: bis zum Ende der Sicherung, nicht weiter. Die Frage
        # ist "laeuft sie wieder an", nicht "spiele WAL bis heute nach" - das
        # waere eine andere Frage und dauert um Groessenordnungen laenger.
        #
        # Mit Namen: laeuft die Zeit ab, laeuft der Container weiter und muss
        # beim Aufraeumen auffindbar sein.
        _docker(
            "run",
            "--rm",
            "--name",
            f"{container}-restore",
            "-v",
            f"{volume}:{VERIFY_PGDATA}",
            *sum((["-v", m] for m in mounts), []),
            *_pgbr_als_benutzer(pgbr_image, run_user),
            "--stanza",
            stanza,
            "restore",
            "--type=immediate",
            "--target-action=promote",
            timeout=umgebung.get("restore_timeout", VERIFY_RESTORE_TIMEOUT),
        )
        ergebnis.update(
            _verify_start_and_read(
                pg_image,
                volume,
                mounts,
                container,
                user=umgebung.get("db_user", VERIFY_DB_USER),
            )
        )
        ergebnis["result"] = "passed"
    except VerifyFailed as ex:
        ergebnis["result"] = "failed"
        ergebnis["error"] = str(ex)[-2000:]
    except Exception as ex:  # noqa: BLE001
        # Mit Rueckverfolgung: ein unerwarteter Fehler in der Probe selbst ist
        # sonst nicht auffindbar - "TypeError: expected str" ohne Stelle sagt
        # niemandem, wo er suchen soll.
        ergebnis["result"] = "failed"
        ergebnis["error"] = (
            f"{type(ex).__name__}: {ex}\n" + traceback.format_exc()
        )[-2000:]
    finally:
        liegengeblieben = _verify_cleanup(container, volume)
        if liegengeblieben:
            ergebnis["cleanup_error"] = liegengeblieben

    ergebnis["seconds"] = int(time.time() - begonnen)
    return ergebnis


def run_verify(config, stanza=None):
    """Eine Rueckspielprobe an den Sicherungen DIESES Projekts."""
    stanza = stanza or _stanza(config)
    try:
        pgbr_image, pg_image = _verify_images(config)
        umgebung = {
            "pgbackrest_image": pgbr_image,
            "postgres_image": pg_image,
            "mounts": _verify_mounts(config),
            "run_user": None,  # im Projektabbild fuehrt gosu zum Ziel
            "bench": socket.gethostname(),
            "store": "projekt",
        }
        cipher_env = _verify_cipher_env(config)
    except VerifyFailed as ex:
        # Auch das ist ein ERGEBNIS, kein Absturz - sonst sieht die
        # Ueberwachung "keine Probe gelaufen" statt "Probe gescheitert".
        return {
            "area": stanza,
            "bench": socket.gethostname(),
            "checked_at": int(time.time()),
            "result": "failed",
            "error": str(ex)[-2000:],
            "seconds": 0,
            "store": "projekt",
        }
    except Exception as ex:  # noqa: BLE001
        return {
            "area": stanza,
            "bench": socket.gethostname(),
            "checked_at": int(time.time()),
            "result": "failed",
            "error": f"{type(ex).__name__}: {ex}"[-2000:],
            "seconds": 0,
            "store": "projekt",
        }
    with _docker_run_env(cipher_env):
        return _probe(umgebung, stanza)


# --------------------------------------------------------------------------- #
# Der Pruefstand: dieselbe Probe, aber an FREMDEN Bereichen                     #
# --------------------------------------------------------------------------- #

BENCH_PFLICHTFELDER = ("repo_host", "cert_dir", "pgbackrest_image")
BENCH_PFLICHTFELDER_S3 = (
    "s3_endpoint",
    "s3_bucket",
    "s3_key",
    "s3_key_secret",
    "pgbackrest_image",
)


def _seconds_setting(bench, key, default, stanza):
    """A per-area time limit from the bench config, in whole seconds > 0.

    An invalid value fails as a config error before anything runs.
    """
    wert = bench.get(key, default)
    # bool is an int in Python - `true` would otherwise mean one second.
    if isinstance(wert, bool) or not isinstance(wert, int) or wert <= 0:
        raise VerifyFailed(
            f"{key} fuer {stanza} ungueltig: {wert!r} "
            "(erwartet: ganze Sekunden > 0)"
        )
    return wert


def _protocol_timeout(bench, stanza):
    """protocol-timeout fuer die pgbackrest.conf des Pruefstands, geprueft.

    Ein ungueltiger Wert soll als Konfigurationsfehler auffallen und nicht
    erst als Startfehler von pgBackRest im Container.
    """
    wert = bench.get("protocol_timeout", VERIFY_PROTOCOL_TIMEOUT)
    # bool ist in Python ein int - `true` waere sonst eine Sekunde.
    if (
        isinstance(wert, bool)
        or not isinstance(wert, int)
        or wert <= VERIFY_DB_TIMEOUT
    ):
        raise VerifyFailed(
            f"protocol_timeout fuer {stanza} ungueltig: {wert!r} "
            f"(erwartet: ganze Sekunden > {VERIFY_DB_TIMEOUT}, "
            "pgBackRest verlangt mehr als db-timeout)"
        )
    return wert


def _process_max(bench, stanza):
    """process-max for the bench's pgbackrest.conf, checked.

    pgBackRest accepts 1 to 999. An invalid value fails as a config error
    before anything runs, not as a start error inside the container.
    """
    wert = bench.get("process_max", BENCH_PROCESS_MAX)
    # bool is an int in Python - `true` would otherwise mean one process.
    if (
        isinstance(wert, bool)
        or not isinstance(wert, int)
        or not 1 <= wert <= 999
    ):
        raise VerifyFailed(
            f"process_max fuer {stanza} ungueltig: {wert!r} "
            "(erwartet: ganze Zahl von 1 bis 999)"
        )
    return wert


def _db_user(bench, stanza):
    """The role the restore probe connects as, checked.

    It is passed to psql as an argument, so a value starting with "-" would be
    read as an option; whitespace or an empty string can never be a role here.
    """
    wert = bench.get("db_user", VERIFY_DB_USER)
    if (
        not isinstance(wert, str)
        or not wert
        or wert.startswith("-")
        or any(c.isspace() for c in wert)
    ):
        raise VerifyFailed(
            f"db_user fuer {stanza} ungueltig: {wert!r} "
            '(erwartet: Rollenname, z. B. "postgres")'
        )
    return wert


def bench_conf_text(bench, stanza):
    """Die pgbackrest.conf, mit der der Pruefstand liest.

    Zwei Formen, weil es zwei Arten von Bestand gibt und sie strukturell
    verschieden sind, nicht nur anders benannt:

      tls  ein pgBackRest-Repo-Host, der uns ueber sein eigenes Protokoll
           bedient - dort weist ein CLIENT-ZERTIFIKAT aus, wer wir sind.
      s3   ein Objektspeicher, der uns Dateien gibt - dort ist es ein
           SCHLUeSSELPAAR, und der Bestand ist ein Pfad im Bucket.

    Bewusst nur lesend gedacht: hier steht kein pg1-path eines laufenden
    Clusters, sondern der Pfad, unter den zurueckgespielt wird.
    """
    zeilen = ["[global]"]

    if bench.get("repo_type") == "s3":
        zeilen += [
            "repo1-type=s3",
            f"repo1-s3-endpoint={bench['s3_endpoint']}",
            f"repo1-s3-bucket={bench['s3_bucket']}",
            f"repo1-s3-region={bench.get('s3_region', 'us-east-1')}",
            f"repo1-s3-key={bench['s3_key']}",
            f"repo1-s3-key-secret={bench['s3_key_secret']}",
            # MinIO und die meisten selbstbetriebenen Speicher adressieren den
            # Bucket ueber den PFAD, nicht ueber den Hostnamen. Bei einem
            # Anbieter mit eigenem DNS je Bucket waere es andersherum -
            # deshalb einstellbar und nicht festgenagelt.
            f"repo1-s3-uri-style={bench.get('s3_uri_style', 'path')}",
            f"repo1-path={bench.get('s3_path', '/')}",
        ]
        if bench.get("storage_ca_file"):
            # Das Zertifikat wird GEPRUEFT, nicht blind angenommen: sonst
            # koennte sich zwischen Pruefstand und Bestand jemand dazwischen
            # setzen, und die Probe wuerde ihn bestaetigen.
            zeilen += [
                "repo1-storage-ca-file=/etc/pgbackrest/cert/storage-ca.crt",
                "repo1-storage-verify-tls=y",
            ]
    else:
        zeilen += [
            f"repo1-host={bench['repo_host']}",
            "repo1-host-type=tls",
            f"repo1-host-port={bench.get('repo_port', 443)}",
            "repo1-host-ca-file=/etc/pgbackrest/cert/ca.crt",
            "repo1-host-cert-file=/etc/pgbackrest/cert/client.crt",
            "repo1-host-key-file=/etc/pgbackrest/cert/client.key",
        ]

    if bench.get("cipher_pass"):
        zeilen += [
            f"repo1-cipher-type={bench.get('cipher_type', 'aes-256-cbc')}",
            f"repo1-cipher-pass={bench['cipher_pass']}",
        ]
    zeilen += [
        "log-level-console=info",
        "log-level-file=off",
        f"process-max={_process_max(bench, stanza)}",
        f"protocol-timeout={_protocol_timeout(bench, stanza)}",
        "",
        f"[{stanza}]",
        f"pg1-path={VERIFY_PGDATA}",
        "",
    ]
    return "\n".join(zeilen)


def _bench_environment(bench, stanza, arbeitsordner):
    """Konfiguration und Zertifikat fuer EINEN Bereich bereitlegen.

    Die abgelegten Dateien gehoeren dem Benutzer, unter dem der Container
    laeuft - nicht root und nicht allen. In der Konfiguration steht die
    Passphrase; sie lesbar fuer jeden zu machen waere der bequeme, falsche Weg.
    """
    ist_s3 = bench.get("repo_type") == "s3"
    pflicht = BENCH_PFLICHTFELDER_S3 if ist_s3 else BENCH_PFLICHTFELDER
    fehlend = [f for f in pflicht if not bench.get(f)]
    if not ist_s3 and not bench.get("cert_dir") and bench.get("client_cert"):
        fehlend = [f for f in fehlend if f != "cert_dir"]
    if fehlend:
        raise VerifyFailed(
            "in der Pruefstand-Konfiguration fehlt: " + ", ".join(fehlend)
        )

    run_user = bench.get("run_user", "999:999")
    uid, _, gid = run_user.partition(":")
    uid, gid = int(uid), int(gid or uid)

    ordner = Path(arbeitsordner)
    # Zuerst der Ordner selbst: er kommt von mkdtemp und gehoert root mit 0700.
    # Wer das erst am Ende macht, verliert es beim naechsten Zweig, der frueher
    # zurueckkehrt - genau das ist mir hier passiert.
    os.chown(ordner, uid, gid)
    (ordner / "pgbackrest.conf").write_text(bench_conf_text(bench, stanza))
    os.chmod(ordner / "pgbackrest.conf", 0o600)
    os.chown(ordner / "pgbackrest.conf", uid, gid)

    cert_ziel = ordner / "cert"
    cert_ziel.mkdir(mode=0o700, exist_ok=True)
    os.chown(cert_ziel, uid, gid)

    if ist_s3:
        # Ein Objektspeicher weist uns ueber ein Schluesselpaar aus, nicht
        # ueber ein Zertifikat. Hierher kommt nur die CA, gegen die SEIN
        # Zertifikat geprueft wird - und auch die nur, wenn eine angegeben ist.
        quelle = bench.get("storage_ca_file")
        if quelle:
            if not Path(quelle).exists():
                raise VerifyFailed(f"die Speicher-CA {quelle} fehlt")
            ziel = cert_ziel / "storage-ca.crt"
            ziel.write_bytes(Path(quelle).read_bytes())
            os.chmod(ziel, 0o600)
            os.chown(ziel, uid, gid)
        return {
            "pgbackrest_image": bench["pgbackrest_image"],
            "postgres_image": bench.get("postgres_image")
            or bench["pgbackrest_image"],
            # Je Postgres-Hauptversion ein Abbild, z.B. {"16": ..., "17": ...}.
            # Fehlt der Eintrag, bleibt es beim einen Abbild von oben.
            "postgres_images": bench.get("postgres_images") or {},
            "mounts": [f"{ordner}:/etc/pgbackrest:ro"],
            "run_user": run_user,
            "bench": bench.get("bench") or socket.gethostname(),
        }

    # Das Zertifikat kommt entweder aus dem Umschlag des Bereichs (dann ist es
    # das des KUNDEN und gilt nur fuer dessen Stanza) oder aus einem Ordner.
    # Der Umschlag ist der bessere Weg - siehe open_envelope().
    aus_umschlag = {
        "client.crt": bench.get("client_cert"),
        "client.key": bench.get("client_key"),
    }
    for datei in ("ca.crt", "client.crt", "client.key"):
        inhalt = aus_umschlag.get(datei)
        if inhalt:
            (cert_ziel / datei).write_text(inhalt)
        else:
            if not bench.get("cert_dir"):
                raise VerifyFailed(
                    f"fuer {datei} gibt es weder einen Umschlag noch cert_dir"
                )
            quelle = Path(bench["cert_dir"]) / datei
            if not quelle.exists():
                raise VerifyFailed(f"das Zertifikat {quelle} fehlt")
            (cert_ziel / datei).write_bytes(quelle.read_bytes())
        os.chmod(cert_ziel / datei, 0o600)
        os.chown(cert_ziel / datei, uid, gid)

    return {
        "pgbackrest_image": bench["pgbackrest_image"],
        "postgres_image": bench.get("postgres_image")
        or bench["pgbackrest_image"],
        "postgres_images": bench.get("postgres_images") or {},
        "mounts": [f"{ordner}:/etc/pgbackrest:ro"],
        "run_user": run_user,
        "bench": bench.get("bench") or socket.gethostname(),
    }


def open_envelope(identity, pfad):
    """Einen age-Umschlag lesen.

    Der Anmeldedienst legt beim Freigeben eines Bereichs einen Umschlag ab,
    verschluesselt gegen einen OEFFENTLICHEN Schluessel - der Backup-Server
    kann ihn also anlegen, aber nicht oeffnen. Genau deshalb darf er offen
    herumliegen.

    Drin steht alles, was zum Zurueckspielen noetig ist: Repository,
    Passphrase UND das Zertifikat des Kunden. Dass das Zertifikat mitkommt,
    ist der eigentliche Gewinn: der Pruefstand braucht dadurch KEIN eigenes,
    das auf alle Bereiche berechtigt waere - er nimmt je Bereich das des
    Kunden. pgBackRest kennt kein Nur-Lese-Zertifikat, ein Sammelzertifikat
    duerfte also ueberall auch schreiben.
    """
    if not identity:
        raise VerifyFailed(
            "fuer Umschlaege fehlt der private age-Schluessel "
            "(age_identity in der Pruefstand-Konfiguration)"
        )
    if not os.path.exists(identity):
        raise VerifyFailed(f"der age-Schluessel {identity} ist nicht da")

    out = subprocess.run(
        ["age", "--decrypt", "-i", identity, pfad],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if out.returncode != 0:
        raise VerifyFailed(
            f"der Umschlag {os.path.basename(pfad)} laesst sich nicht "
            "oeffnen: " + (out.stderr or "").strip()[-300:]
        )
    try:
        return json.loads(out.stdout)
    except ValueError as ex:
        raise VerifyFailed(f"der Umschlag enthaelt kein JSON: {ex}") from ex


def newest_envelope(ordner, stanza):
    """Der juengste Umschlag eines Bereichs, oder None.

    Eine zweite Freigabe legt eine zweite Datei an, statt die erste zu
    ueberschreiben - der juengste gilt, denn er traegt die Zugangsdaten, die
    zuletzt ausgegeben wurden.
    """
    if not ordner or not os.path.isdir(ordner):
        return None
    treffer = sorted(
        p
        for p in os.listdir(ordner)
        if p.startswith(f"{stanza}-") and p.endswith(".age")
    )
    return os.path.join(ordner, treffer[-1]) if treffer else None


def envelope_areas(ordner):
    """Welche Bereiche im Umschlag-Ordner liegen."""
    if not ordner or not os.path.isdir(ordner):
        return []
    namen = set()
    for p in os.listdir(ordner):
        if p.endswith(".age") and "-" in p:
            namen.add(p.rsplit("-", 1)[0])
    return sorted(namen)


def _from_envelope(bench, stanza):
    """Die Angaben eines Bereichs aus seinem Umschlag ergaenzen.

    Was schon in der Konfiguration steht, bleibt stehen - so laesst sich ein
    einzelner Wert von Hand uebersteuern, ohne den Umschlag anzufassen.
    """
    pfad = newest_envelope(bench.get("envelope_dir"), stanza)
    if not pfad:
        return bench
    daten = open_envelope(bench.get("age_identity"), pfad)

    ergaenzt = dict(bench)
    for aus, nach in (
        ("repo_host", "repo_host"),
        ("s3_endpoint", "s3_endpoint"),
        ("s3_bucket", "s3_bucket"),
        ("repo_port", "repo_port"),
        ("cipher_type", "cipher_type"),
        ("cipher_pass", "cipher_pass"),
        ("client_cert", "client_cert"),
        ("client_key", "client_key"),
    ):
        if daten.get(aus) and not ergaenzt.get(nach):
            ergaenzt[nach] = daten[aus]
    ergaenzt["umschlag"] = os.path.basename(pfad)
    return ergaenzt


def _store_name(bench):
    """Wie der gepruefte Bestand in den Nachweisen heisst.

    Frei benennbar, weil "s3" ueber mehrere Bestaende hinweg nichts
    unterscheidet, sobald es zwei davon gibt. Ohne Angabe bleibt die Art
    uebrig - das ist immer noch besser als gar nichts.
    """
    name = (bench.get("store") or "").strip()
    return name or ("s3" if bench.get("repo_type") == "s3" else "tls")


def run_verify_bench(bench, stanza):
    """Eine Rueckspielprobe des PRUEFSTANDS an einem fremden Bereich."""
    eigen = dict(bench)
    eigen.update((bench.get("stanzas") or {}).get(stanza) or {})
    arbeitsordner = tempfile.mkdtemp(prefix=f"verify-{stanza}-")
    try:
        eigen = _from_envelope(eigen, stanza)
        umgebung = _bench_environment(eigen, stanza, arbeitsordner)
        umgebung["store"] = _store_name(eigen)
        umgebung["max_backup_age"] = eigen.get(
            "max_backup_age", VERIFY_MAX_BACKUP_AGE
        )
        umgebung["restore_timeout"] = _seconds_setting(
            eigen, "restore_timeout", VERIFY_RESTORE_TIMEOUT, stanza
        )
        umgebung["db_user"] = _db_user(eigen, stanza)
    except VerifyFailed as ex:
        shutil.rmtree(arbeitsordner, ignore_errors=True)
        return {
            "area": stanza,
            "bench": eigen.get("bench") or socket.gethostname(),
            "checked_at": int(time.time()),
            "result": "failed",
            "error": str(ex)[-2000:],
            "seconds": 0,
            "store": _store_name(eigen),
        }
    try:
        return _probe(umgebung, stanza)
    finally:
        shutil.rmtree(arbeitsordner, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Bestandspruefung: sind die abgelegten Bytes noch heil?                        #
# --------------------------------------------------------------------------- #


def _read_verify_output(text, stanza):
    """Was `pgbackrest verify` wirklich sagt - und was es nicht sagt.

    Beim ersten echten Lauf zeigte sich, dass die naheliegende Annahme falsch
    ist: verify gibt bei einem sauberen Bestand **keine** Statuszeile aus.
    Es protokolliert die gefundenen WAL-Bereiche und endet mit "verify command
    end: completed successfully" - fertig. Eine Zeile "stanza: X / status: ..."
    erscheint nur, wenn etwas nicht stimmt.

    Deshalb wird hier auf PROBLEME gelesen, nicht auf ein Urteil. Und weil
    verify sich auch bei Maengeln mit 0 beendet, ist der Rueckgabewert
    weiterhin unbrauchbar.

    Zurueck kommt (urteil, meldungen, bereiche):
      urteil    "ok", "error", oder None wenn der Lauf gar nicht durchlief
      meldungen die beanstandeten Zeilen
      bereiche  die zusammenhaengenden WAL-Abschnitte je archiveId

    Die Bereiche sind der eigentliche Gewinn dieser Pruefung. Steht dort mehr
    als ein Abschnitt je archiveId, fehlen WAL-Segmente dazwischen - und
    zwischen zwei Abschnitten laesst sich auf keinen Zeitpunkt
    wiederherstellen. pgBackRest nennt das nicht Fehler (vor der ersten
    Sicherung ist eine Luecke normal), fuer uns ist es die Frage, wegen der
    wir ueberhaupt pruefen.
    """
    bereiche = []
    meldungen = []
    lief_durch = False
    in_status = False

    for zeile in text.splitlines():
        blank = zeile.strip()
        if "verify command end" in blank:
            lief_durch = True
        if "wal start:" in blank and "archiveId:" in blank:
            teil = blank.split("archiveId:", 1)[1]
            kennung = teil.split(",", 1)[0].strip()
            start = teil.split("wal start:", 1)[1].split(",", 1)[0].strip()
            stop = teil.rsplit("wal stop:", 1)[1].strip()
            bereiche.append({"archive": kennung, "von": start, "bis": stop})
            continue
        if "ERROR:" in blank:
            meldungen.append(blank.split("ERROR:", 1)[1].strip())
            continue
        if "status:" in blank:
            in_status = blank.split("status:", 1)[1].strip() != "ok"
            if in_status:
                meldungen.append(
                    "status: " + blank.split("status:", 1)[1].strip()
                )
            continue
        # Die Einzelheiten stehen eingerueckt UNTER der Statuszeile.
        if in_status and blank and not blank[:4].isdigit():
            meldungen.append(blank)

    if not lief_durch:
        return None, meldungen, bereiche
    return ("error" if meldungen else "ok"), meldungen, bereiche


def _timeline(segment):
    """The timeline of a WAL segment: the first 8 of its 24 hex digits."""
    return segment[:8]


def _position(segment):
    """The position of a WAL segment, comparable across timelines."""
    return segment[8:]


def _wal_ranges_per_timeline(bereiche):
    """(archiveId, timeline) -> its ranges, in the order of the WAL."""
    je_zeitlinie = {}
    for b in sorted(bereiche, key=lambda b: b["von"]):
        schluessel = (b["archive"], _timeline(b["von"]))
        je_zeitlinie.setdefault(schluessel, []).append(b)
    return je_zeitlinie


def _oldest_backup_starts(info):
    """(archiveId, timeline) -> first WAL segment of its oldest backup.

    From `info --output=json`. The archiveId is major version and db id
    ("16-1"); every backup points to its db entry through database.id.
    """
    daten = (info or [{}])[0]
    kennungen = {
        e.get("id"): f"{e.get('version')}-{e.get('id')}"
        for e in daten.get("db") or []
    }
    starts = {}
    for backup in daten.get("backup") or []:
        kennung = kennungen.get((backup.get("database") or {}).get("id"))
        start = (backup.get("archive") or {}).get("start")
        if not kennung or not start:
            continue
        schluessel = (kennung, _timeline(start))
        starts[schluessel] = min(start, starts.get(schluessel, start))
    return starts


def _count_wal_gaps(bereiche, starts, segment_size):
    """Missing WAL as (all gaps, gaps a restore would hit).

    Counted per archiveId, timeline by timeline. Timelines are compared by
    their position only (the 16 hex digits behind the timeline; equal length,
    so comparing the text compares the position). A gap is:

    - a hole between two ranges of one timeline,
    - a hole at the switch: the timeline begins later than right behind the
      older ones. A timeline that begins before their end runs parallel to
      them, so its start is no gap,
    - a missing head: the timeline begins after the start of its own oldest
      backup.

    A restore hits a gap behind the oldest backup that leads there: one on
    the timeline itself, or one on an older timeline from before this one
    began. A gap before that bothers nobody, every new instance has one.

    The names do not tell what a parallel timeline without a backup of its
    own is: a promoted test copy, or the instance itself after a
    point-in-time restore. The `.history` files do not tell either, and may
    be missing in the archive. When in doubt it is a gap:

    - a hole inside such a timeline counts like any other,
    - its end does not hide a hole at a later switch. Only a timeline that
      begins exactly there continues it.

    With `starts` None (backups unreadable) every gap counts in both.
    """

    def dahinter(position):
        return _position(_next_wal_segment("0" * 8 + position, segment_size))

    alle = nach_sicherung = 0
    haupt_enden = {}
    neben_enden = {}
    for (kennung, zeitlinie), abschnitte in sorted(
        _wal_ranges_per_timeline(bereiche).items()
    ):
        beginn = _position(abschnitte[0]["von"])
        letztes = _position(abschnitte[-1]["bis"])
        eigene = (starts or {}).get((kennung, zeitlinie))
        haupt = haupt_enden.get(kennung)
        neben = neben_enden.setdefault(kennung, [])
        loch_am_wechsel = (
            haupt is not None
            and beginn > dahinter(haupt)
            and not any(beginn in (ende, dahinter(ende)) for ende in neben)
        )
        if haupt is not None and beginn < haupt and not eigene:
            neben.append(letztes)
        else:
            haupt_enden[kennung] = max(letztes, haupt or "")

        sicherungen = [
            _position(start)
            for (k, z), start in (starts or {}).items()
            if k == kennung and z < zeitlinie and _position(start) <= beginn
        ]
        kopf_getroffen = loch_am_wechsel and bool(sicherungen)
        if eigene:
            sicherungen.append(_position(eigene))
            kopf_getroffen = kopf_getroffen or beginn > _position(eigene)

        alle += len(abschnitte) - 1 + int(loch_am_wechsel or kopf_getroffen)
        nach_sicherung += int(kopf_getroffen)
        if sicherungen:
            nach_sicherung += sum(
                1
                for b in abschnitte[1:]
                if _position(b["von"]) > min(sicherungen)
            )
    return alle, alle if starts is None else nach_sicherung


def _wal_timeline_switches(bereiche, starts):
    """Timelines nobody expects: WAL, but no backup of their own.

    Reported are timelines newer than the oldest one with a backup in the
    same archiveId - either a side branch (something else archived into this
    repository) or a promotion that no backup followed yet. Older timelines
    are the past from before the oldest backup.
    With `starts` None (backups unreadable) every timeline but the first of
    an archiveId is reported.
    """
    je_zeitlinie = _wal_ranges_per_timeline(bereiche)
    mit_sicherung = je_zeitlinie if starts is None else starts
    aelteste = {}
    for kennung, zeitlinie in mit_sicherung:
        aelteste[kennung] = min(zeitlinie, aelteste.get(kennung, zeitlinie))
    return [
        {
            "archive": kennung,
            "timeline": zeitlinie,
            "von": abschnitte[0]["von"],
            "bis": abschnitte[-1]["bis"],
        }
        for (kennung, zeitlinie), abschnitte in sorted(je_zeitlinie.items())
        if kennung in aelteste
        and zeitlinie > aelteste[kennung]
        and (starts is None or (kennung, zeitlinie) not in starts)
    ]


def _pgbr_bench_run(umgebung, *args, timeout):
    """Run one pgbackrest command of the bench against the area's repository.

    The container gets a fixed name: the run's `container_prefix` (area and
    run id) plus a counter, so each call is unique and can be found again.
    If the docker client is abandoned - timeout, Ctrl-C, SIGTERM - the
    container is stopped by that name; a note on anything left running goes
    to umgebung["cleanup_errors"]. The exception itself is re-raised, so the
    callers keep their handling.
    """
    umgebung.setdefault(
        "container_prefix", f"pgbr-bench-{uuid.uuid4().hex[:10]}"
    )
    umgebung["container_count"] = umgebung.get("container_count", 0) + 1
    name = f"{umgebung['container_prefix']}-{umgebung['container_count']}"
    try:
        return _docker(
            "run",
            "--rm",
            "--name",
            name,
            *sum((["-v", m] for m in umgebung["mounts"]), []),
            *_pgbr_als_benutzer(
                umgebung["pgbackrest_image"], umgebung.get("run_user")
            ),
            *args,
            timeout=timeout,
        )
    except VerifyFailed:
        # The container has exited already and --rm took it away.
        raise
    except BaseException:
        liegengeblieben = _stop_container(name)
        if liegengeblieben:
            umgebung.setdefault("cleanup_errors", []).append(liegengeblieben)
        raise


def _backup_info_bench(umgebung, stanza):
    out = _pgbr_bench_run(
        umgebung, "--stanza", stanza, "info", "--output=json", timeout=300
    )
    return json.loads(out.stdout)


def _backup_starts_bench(umgebung, stanza):
    return _oldest_backup_starts(_backup_info_bench(umgebung, stanza))


# Modes of `repo-verify`. "full" reads the whole repository every time.
# "incremental" reads only backup sets that never passed before, plus the WAL
# each of them needs, and checks the rest of the WAL chain by listing only.
# Meant for append-only stores (object lock) behind a slow link, where a full
# read grows with every week and no longer fits into one night; bit rot of
# objects that were already verified is then the job of the storage itself
# (e.g. a ZFS scrub).
REPO_VERIFY_MODES = ("full", "incremental")

# PostgreSQL's default WAL segment size. Only needed to tell whether two WAL
# segment names follow each other. Overridable per area
# ("wal_segment_size" in bytes) for clusters initialised with another size.
WAL_SEGMENT_SIZE = 16 * 1024 * 1024

# A finished WAL file: <segment>-<sha1>[.<compression>]. Anchored at the end
# like pgBackRest's own WAL_SEGMENT_FILE_REGEXP, so leftovers such as
# "<segment>-<sha1>.zst.pgbackrest.tmp" from an interrupted upload are ignored
# instead of being counted as a second copy of the segment.
_WAL_FILE_RE = re.compile(
    r"^(?P<archive>[0-9]+-[0-9]+)/[0-9A-F]{16}/(?P<segment>[0-9A-F]{24})"
    r"-[0-9a-f]{40}(\.(gz|bz2|lz4|zst|xz))?$"
)


def _repo_verify_mode(bench, stanza):
    """The configured mode, checked before anything is read."""
    modus = bench.get("repo_verify_mode", "full")
    if modus not in REPO_VERIFY_MODES:
        raise VerifyFailed(
            f"repo_verify_mode fuer {stanza} ungueltig: {modus!r} "
            f"(erwartet: {' oder '.join(REPO_VERIFY_MODES)})"
        )
    if modus == "incremental" and not bench.get("repo_verify_state"):
        raise VerifyFailed(
            f"repo_verify_mode incremental fuer {stanza} braucht "
            "repo_verify_state (Datei, die sich die gepruefte Sicherungen "
            "merkt)"
        )
    return modus


def _wal_segment_size(bench, stanza):
    wert = bench.get("wal_segment_size", WAL_SEGMENT_SIZE)
    # A valid size is a power of two that divides the 4 GiB of one WAL log
    # file evenly - anything else is a typo.
    if (
        isinstance(wert, bool)
        or not isinstance(wert, int)
        or wert <= 0
        or wert & (wert - 1)
        or wert > 0x100000000
    ):
        raise VerifyFailed(
            f"wal_segment_size fuer {stanza} ungueltig: {wert!r} "
            "(erwartet: Bytes, Zweierpotenz, z. B. 16777216)"
        )
    return wert


def _next_wal_segment(segment, segment_size):
    """The segment name that follows `segment` on the same timeline."""
    timeline = segment[:8]
    log = int(segment[8:16], 16)
    seg = int(segment[16:24], 16) + 1
    if seg == 0x100000000 // segment_size:
        log, seg = log + 1, 0
    return f"{timeline}{log:08X}{seg:08X}"


def _wal_ranges_from_listing(listing, segment_size):
    """WAL ranges per archiveId from `repo-ls --recurse --output=json`.

    Same rules as `pgbackrest verify`: a range ends where the next segment is
    missing or the timeline changes, and a segment stored twice (with
    different checksums) is a defect and does not count as present.
    Returns (ranges, messages) with ranges in the format of
    _read_verify_output.
    """
    je_kennung = {}
    for name in listing or {}:
        treffer = _WAL_FILE_RE.match(name)
        if treffer:
            je_kennung.setdefault(treffer["archive"], []).append(
                treffer["segment"]
            )

    bereiche = []
    meldungen = []
    for kennung in sorted(je_kennung, key=lambda k: int(k.rsplit("-", 1)[1])):
        segmente = sorted(je_kennung[kennung])
        doppelt = {s for s in segmente if segmente.count(s) > 1}
        for s in sorted(doppelt):
            meldungen.append(f"doppeltes WAL-Segment {s} in {kennung}")
        bereich = None
        for s in sorted(set(segmente) - doppelt):
            if (
                bereich
                and _next_wal_segment(bereich["bis"], segment_size) == s
            ):
                bereich["bis"] = s
                continue
            bereich = {"archive": kennung, "von": s, "bis": s}
            bereiche.append(bereich)
    return bereiche, meldungen


def _backup_labels(info):
    """All backup set labels of the stanza, oldest first."""
    daten = (info or [{}])[0]
    return sorted(
        b["label"] for b in daten.get("backup") or [] if b.get("label")
    )


def _load_verified(pfad, store, stanza):
    """Labels that already passed, from the state file of incremental mode.

    A missing file is a first run. An unreadable one is an error: silently
    starting from scratch would hide that the state got lost.
    """
    if not os.path.exists(pfad):
        return {}
    try:
        with open(pfad) as fh:
            daten = json.load(fh)
    except (OSError, ValueError) as ex:
        raise VerifyFailed(
            f"repo_verify_state {pfad} nicht lesbar: {ex}"
        ) from ex
    return dict(
        ((daten.get(store) or {}).get(stanza) or {}).get("verified") or {}
    )


def _save_verified(pfad, store, stanza, verified):
    """Write the state atomically, so an abort never leaves half a file."""
    daten = {}
    if os.path.exists(pfad):
        with open(pfad) as fh:
            daten = json.load(fh)
    daten.setdefault(store, {}).setdefault(stanza, {})["verified"] = verified
    os.makedirs(os.path.dirname(os.path.abspath(pfad)), exist_ok=True)
    tmp = f"{pfad}.tmp"
    with open(tmp, "w") as fh:
        json.dump(daten, fh, indent=1, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, pfad)


def _set_wal_gap_fields(ergebnis, bereiche, starts, segment_size):
    """The wal_* fields of the result: ranges, gaps and timeline switches.

    `starts` is a callable, so the info call only happens when there is
    something to judge: a gap or a second timeline.
    """
    ergebnis["wal_bereiche"] = bereiche
    ergebnis["wal_gaps"] = 0
    ergebnis["wal_gaps_after_backup"] = 0
    ergebnis["wal_timeline_switches"] = []
    # One range per archiveId: neither a gap nor a second timeline.
    if len(bereiche) == len({b["archive"] for b in bereiche}):
        return
    try:
        sicherungen = starts()
    except Exception as ex:  # noqa: BLE001
        # Not measured must not look like "no gap": then every gap counts,
        # and every further timeline is reported.
        sicherungen = None
        ergebnis["wal_gaps_note"] = (
            f"Sicherungen nicht lesbar, alle Luecken und Zeitlinien-Wechsel "
            f"gezaehlt: {type(ex).__name__}: {ex}"
        )[:500]
    ergebnis["wal_gaps"], ergebnis["wal_gaps_after_backup"] = _count_wal_gaps(
        bereiche, sicherungen, segment_size
    )
    ergebnis["wal_timeline_switches"] = _wal_timeline_switches(
        bereiche, sicherungen
    )


def _repo_verify_full(eigen, umgebung, stanza, timeout, ergebnis):
    segment_size = _wal_segment_size(eigen, stanza)
    out = _pgbr_bench_run(
        umgebung,
        "--stanza",
        stanza,
        "verify",
        # detail, weil erst auf dieser Stufe die WAL-Bereiche im Log
        # stehen - und damit die Luecken, um die es geht.
        "--log-level-console=detail",
        timeout=timeout,
    )
    text = (out.stdout or "") + (out.stderr or "")
    urteil, meldungen, bereiche = _read_verify_output(text, stanza)
    _set_wal_gap_fields(
        ergebnis,
        bereiche,
        lambda: _backup_starts_bench(umgebung, stanza),
        segment_size,
    )
    if urteil is None:
        ergebnis["result"] = "failed"
        ergebnis["error"] = "verify ist nicht durchgelaufen:\n" + text[-1500:]
    elif urteil == "ok":
        ergebnis["result"] = "passed"
    else:
        ergebnis["result"] = "failed"
        ergebnis["error"] = "; ".join(meldungen)[:2000]
    ergebnis["meldungen"] = meldungen[:20]


def _repo_verify_incremental(eigen, umgebung, stanza, timeout, ergebnis):
    """Verify only the backup sets that never passed, then the WAL chain.

    Each new set runs as `verify --set <label>`: that reads the set's own
    files, the files it references in older sets and the WAL needed to make
    it consistent. A set is remembered only after it passed, right away, so
    progress survives a later timeout. The WAL between the sets is checked
    for gaps by listing the archive, without reading it.
    """
    frist = time.monotonic() + timeout
    pfad = eigen["repo_verify_state"]
    store = ergebnis["store"]
    segment_size = _wal_segment_size(eigen, stanza)

    info = _backup_info_bench(umgebung, stanza)
    labels = _backup_labels(info)
    geprueft = _load_verified(pfad, store, stanza)
    # Expired sets drop out, so the state does not grow without end.
    geprueft = {k: v for k, v in geprueft.items() if k in labels}
    neu = [label for label in labels if label not in geprueft]

    meldungen = []
    bestanden = []
    beanstandet = []
    offen = list(neu)
    for label in neu:
        rest = int(frist - time.monotonic())
        if rest <= 0:
            break
        try:
            out = _pgbr_bench_run(
                umgebung,
                "--stanza",
                stanza,
                "verify",
                "--set",
                label,
                "--log-level-console=detail",
                timeout=rest,
            )
        except subprocess.TimeoutExpired:
            break
        except VerifyFailed as ex:
            # One unreadable set must not hide the state of the others.
            offen.remove(label)
            beanstandet.append(label)
            meldungen.append(f"{label}: {ex}"[:500])
            continue
        offen.remove(label)
        text = (out.stdout or "") + (out.stderr or "")
        urteil, gefunden, _ = _read_verify_output(text, stanza)
        if urteil == "ok":
            bestanden.append(label)
            geprueft[label] = int(time.time())
            _save_verified(pfad, store, stanza, geprueft)
        elif urteil is None:
            beanstandet.append(label)
            meldungen.append(
                f"{label}: verify ist nicht durchgelaufen: {text[-300:]}"
            )
        else:
            beanstandet.append(label)
            meldungen += [f"{label}: {m}" for m in gefunden]
    # Also when nothing was new: a run that expired sets must not leave
    # them in the state.
    _save_verified(pfad, store, stanza, geprueft)

    listing = json.loads(
        _pgbr_bench_run(
            umgebung,
            "repo-ls",
            f"archive/{stanza}",
            "--recurse",
            "--output=json",
            timeout=1800,
        ).stdout
    )
    bereiche, wal_meldungen = _wal_ranges_from_listing(listing, segment_size)
    meldungen += wal_meldungen
    _set_wal_gap_fields(
        ergebnis, bereiche, lambda: _oldest_backup_starts(info), segment_size
    )

    ergebnis["mode"] = "incremental"
    ergebnis["sets_total"] = len(labels)
    ergebnis["sets_verified"] = bestanden
    ergebnis["sets_failed"] = beanstandet
    ergebnis["sets_open"] = offen
    if offen:
        meldungen.append(
            f"Zeitlimit {timeout}s erreicht, {len(offen)} Sicherung(en) "
            f"noch nicht geprueft (naechster Lauf macht weiter): "
            + ", ".join(offen)
        )
    ergebnis["meldungen"] = meldungen[:20]
    if meldungen:
        ergebnis["result"] = "failed"
        ergebnis["error"] = "; ".join(meldungen)[:2000]
    else:
        ergebnis["result"] = "passed"


def run_repo_verify_bench(bench, stanza):
    """`pgbackrest verify` fuer EINEN fremden Bereich, vom Pruefstand aus.

    Warum hier und nicht auf dem Repo-Host: `verify` muss die abgelegten
    Dateien LESEN, um ihre Pruefsummen nachzurechnen - und der Repo-Host hat
    die Passphrase nicht. Das ist kein Versehen, sondern der Kern des Aufbaus:
    er verwahrt Sicherungen, die er selbst nicht oeffnen kann. Auf dem
    Repo-Host aufgerufen meldet verify darum nur "No usable backup.info file".
    Die Passphrase liegt dort, wo auch die Rueckspielprobe sie herbekommt -
    im age-Umschlag auf dem Pruefstand.

    Beantwortet eine andere Frage als die Rueckspielprobe: die faehrt die
    NEUESTE Sicherung hoch und spielt kein WAL nach. Hier geht es um den
    ganzen Bestand - Luecken im WAL, beschaedigte Bloecke in aelteren
    Sicherungen.

    With repo_verify_mode "incremental" only sets that never passed are read
    (see _repo_verify_incremental).
    """
    eigen = dict(bench)
    eigen.update((bench.get("stanzas") or {}).get(stanza) or {})
    arbeitsordner = tempfile.mkdtemp(prefix=f"repo-verify-{stanza}-")
    begonnen = time.time()
    ergebnis = {
        "area": stanza,
        "bench": eigen.get("bench") or socket.gethostname(),
        "checked_at": int(begonnen),
        "kind": "repo-verify",
        "store": _store_name(eigen),
    }
    umgebung = None
    try:
        eigen = _from_envelope(eigen, stanza)
        timeout = _seconds_setting(
            eigen, "repo_verify_timeout", REPO_VERIFY_TIMEOUT, stanza
        )
        modus = _repo_verify_mode(eigen, stanza)
        umgebung = _bench_environment(eigen, stanza, arbeitsordner)
        umgebung["container_prefix"] = (
            f"repo-verify-{stanza}-{uuid.uuid4().hex[:10]}"
        )
        if modus == "incremental":
            _repo_verify_incremental(
                eigen, umgebung, stanza, timeout, ergebnis
            )
        else:
            _repo_verify_full(eigen, umgebung, stanza, timeout, ergebnis)
    except subprocess.TimeoutExpired as ex:
        ergebnis["result"] = "failed"
        gestoppt = (
            "Pruefcontainer NICHT sicher gestoppt, siehe cleanup_error"
            if (umgebung or {}).get("cleanup_errors")
            else "Pruefcontainer gestoppt"
        )
        ergebnis["error"] = (
            f"Zeitlimit {int(ex.timeout)}s erreicht, verify abgebrochen, "
            f"{gestoppt} (Einstellung repo_verify_timeout)"
        )
    except VerifyFailed as ex:
        ergebnis["result"] = "failed"
        ergebnis["error"] = str(ex)[-2000:]
    except Exception as ex:  # noqa: BLE001
        ergebnis["result"] = "failed"
        ergebnis["error"] = (
            f"{type(ex).__name__}: {ex}\n" + traceback.format_exc()
        )[-2000:]
    finally:
        shutil.rmtree(arbeitsordner, ignore_errors=True)
        liegengeblieben = (umgebung or {}).get("cleanup_errors")
        if liegengeblieben:
            ergebnis["cleanup_error"] = "\n".join(liegengeblieben)[-1000:]
    ergebnis["seconds"] = int(time.time() - begonnen)
    return ergebnis


def _write_proof_file(report_to, ergebnis, infix):
    """Write the proof file of ONE area into ``report_to``.

    Called right after the area ends, not after the last one: the monitoring
    reads these files, and a run over several areas takes hours. Written
    later, a failed area would be reported only when all areas behind it have
    finished.

    The store is part of the NAME, not only of the content: the directory
    collects the proofs of several stores, and whoever looks there should see
    what is missing without opening a file.
    """
    ziel = Path(report_to)
    ziel.mkdir(parents=True, exist_ok=True)
    stempel = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    datei = ziel / (
        f"{ergebnis['area']}-{ergebnis.get('store') or '-'}"
        f"-{infix}{stempel}.json"
    )
    datei.write_text(json.dumps(ergebnis, indent=1, sort_keys=True) + "\n")
    click.secho(f"geschrieben: {datei}", fg="green")


@pgbackrest.command(
    name="verify",
    help=(
        "Restore test: bring the newest backup up as a throwaway postgres and "
        "read real data from it. The only check that says anything about the "
        "CONTENT of the backups - everything else only proves the bytes are "
        "there. Never touches this project's data directory. With "
        "--bench-config it runs the same probe against FOREIGN stanzas, which "
        "is what the dedicated bench machine does."
    ),
)
@click.option("--stanza", default=None, help="verify this stanza only")
@click.option("--json", "as_json", is_flag=True, help="machine readable")
@click.option(
    "--report-to",
    default=None,
    help="directory for the result file, named <stanza>-<timestamp>.json",
)
@click.option(
    "--bench-config",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help=(
        "bench mode: read repository, certificate and stanzas from this JSON "
        "instead of from the current project. No zodoo project needed."
    ),
)
@pass_config
def pgbackrest_verify(config, stanza, as_json, report_to, bench_config):
    if bench_config:
        # Im Pruefstand-Betrieb gibt es kein Projekt - also auch nichts, was
        # RUN_PGBACKREST einschalten koennte. Die Angaben kommen alle aus der
        # Datei.
        with open(bench_config) as fh:
            bench = json.load(fh)
        # Die Bereiche stehen entweder in der Datei oder ergeben sich aus den
        # abgelegten Umschlaegen. Letzteres ist der Normalfall: dann muss beim
        # Anmelden eines neuen Kunden hier nichts nachgetragen werden, und es
        # kann auch nichts vergessen werden.
        bereiche = (
            [stanza]
            if stanza
            else sorted(
                set(bench.get("stanzas") or {})
                | set(envelope_areas(bench.get("envelope_dir")))
            )
        )
        if not bereiche:
            abort(
                f"in {bench_config} steht kein Bereich, und unter "
                f"{bench.get('envelope_dir') or '(kein envelope_dir)'} liegt "
                "auch kein Umschlag"
            )
        # A generator, not a list: each area is reported as soon as it ends
        # (see _write_proof_file).
        ergebnisse = (run_verify_bench(bench, b) for b in bereiche)
    else:
        _ensure_pgbackrest(config)
        ergebnisse = [run_verify(config, stanza)]

    gescheitert = False
    for ergebnis in ergebnisse:
        gescheitert |= ergebnis["result"] != "passed"
        if report_to:
            _write_proof_file(report_to, ergebnis, "")

        if as_json:
            click.echo(json.dumps(ergebnis, indent=1, sort_keys=True))
        elif ergebnis["result"] == "passed":
            click.secho(
                f"{ergebnis['area']}: Rueckspielprobe bestanden - Sicherung "
                f"{ergebnis['backup']} laeuft, {ergebnis['rows']} Zeilen aus "
                f"{ergebnis['table']} gelesen ({ergebnis['seconds']}s).",
                fg="green",
            )
        else:
            click.secho(
                f"{ergebnis['area']}: Rueckspielprobe GESCHEITERT - "
                f"{ergebnis.get('error')}",
                fg="red",
            )
        if not as_json and ergebnis.get("leftovers"):
            click.secho(
                f"{ergebnis['area']}: liegengebliebene Volumes einer frueheren "
                f"Probe - {', '.join(ergebnis['leftovers'])}",
                fg="yellow",
            )
        if not as_json and ergebnis.get("cleanup_error"):
            click.secho(
                f"{ergebnis['area']}: nicht aufgeraeumt - "
                f"{ergebnis['cleanup_error']}",
                fg="yellow",
            )

    if gescheitert:
        sys.exit(1)


@pgbackrest.command(
    name="repo-verify",
    help=(
        "Check the stored bytes themselves: WAL gaps, damaged blocks in older "
        "backups. Different question from `verify`, which brings the NEWEST "
        "backup up and replays no WAL. Bench mode only - it needs the "
        "passphrase, which the repository host deliberately does not have."
    ),
)
@click.option("--stanza", default=None, help="verify this stanza only")
@click.option("--json", "as_json", is_flag=True, help="machine readable")
@click.option(
    "--report-to",
    default=None,
    help="directory for the result file",
)
@click.option(
    "--bench-config",
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="bench mode: repository, certificate and stanzas from this JSON",
)
@pass_config
def pgbackrest_repo_verify(config, stanza, as_json, report_to, bench_config):
    with open(bench_config) as fh:
        bench = json.load(fh)
    bereiche = (
        [stanza]
        if stanza
        else sorted(
            set(bench.get("stanzas") or {})
            | set(envelope_areas(bench.get("envelope_dir")))
        )
    )
    if not bereiche:
        abort(
            f"in {bench_config} steht kein Bereich, und unter "
            f"{bench.get('envelope_dir') or '(kein envelope_dir)'} liegt "
            "auch kein Umschlag"
        )
    # A generator, not a list: each area is reported as soon as it ends
    # (see _write_proof_file).
    ergebnisse = (run_repo_verify_bench(bench, b) for b in bereiche)

    gescheitert = False
    for ergebnis in ergebnisse:
        gescheitert |= ergebnis["result"] != "passed"
        if report_to:
            _write_proof_file(report_to, ergebnis, "repo-")

        if as_json:
            click.echo(json.dumps(ergebnis, indent=1, sort_keys=True))
        elif ergebnis["result"] == "passed":
            gaps = ergebnis.get("wal_gaps") or 0
            click.secho(
                f"{ergebnis['area']} ({ergebnis['store']}): Bestand heil "
                f"({ergebnis['seconds']}s).",
                fg="green",
            )
            if ergebnis.get("mode") == "incremental":
                click.echo(
                    f"  inkrementell: {len(ergebnis['sets_verified'])} neue "
                    f"Sicherung(en) geprueft, {ergebnis['sets_total']} im "
                    "Bestand; WAL dazwischen nur auf Luecken geprueft."
                )
            if gaps:
                relevant = ergebnis.get("wal_gaps_after_backup", gaps)
                # Kein Fehlschlag - pgBackRest nennt das nicht Fehler, und vor
                # der ersten Sicherung ist eine Luecke normal. Aber es muss
                # dastehen: zwischen zwei Abschnitten fuehrt kein Weg auf
                # einen Zeitpunkt zurueck.
                click.secho(
                    f"  ACHTUNG: {gaps} Luecke(n) im WAL, davon {relevant} "
                    "nach der aeltesten Sicherung - "
                    + ", ".join(
                        f"{b['von']}..{b['bis']}"
                        for b in ergebnis.get("wal_bereiche") or []
                    ),
                    fg="yellow",
                )
            for w in ergebnis.get("wal_timeline_switches") or []:
                click.secho(
                    f"  HINWEIS: Zeitlinie {int(w['timeline'], 16)} in "
                    f"{w['archive']} hat WAL, aber keine Sicherung - "
                    f"{w['von']}..{w['bis']}",
                    fg="yellow",
                )
        else:
            click.secho(
                f"{ergebnis['area']} ({ergebnis['store']}): Bestand BEANSTANDET"
                f" - {ergebnis.get('error')}",
                fg="red",
            )

    if gescheitert:
        sys.exit(1)


def _truthy(val):
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def guard_update_enabled(config):
    """True when both pgbackrest and the update-guard setting are on."""
    return _truthy(getattr(config, "run_pgbackrest", "0")) and _truthy(
        getattr(config, "pgbr_guard_update", "0")
    )


# Markers the update guard sets itself. Only these are cleaned up after a good
# update; marks set by hand (`odoo pgbackrest mark`) stay until dropped.
UPDATE_MARK_PREFIX = "pre_update_"
# pg_create_restore_point accepts up to 63 bytes; the name also ends up in a
# directory name and in a shell command line, hence the narrow alphabet.
MARK_NAME = re.compile(r"^[A-Za-z0-9_-]{1,63}$")


def _create_restore_point(config, marker):
    """Set a named restore point and wait until its WAL is in the archive.

    Raises on any failure.
    """
    from .tools import _execute_sql

    conn = config.get_odoo_conn()
    _execute_sql(conn, f"SELECT pg_create_restore_point('{marker}')")
    # The marker lives in a WAL record, so the segment holding it has to be
    # completed and archived before it can be recovered to. Unlike the
    # barman path this needs no sleep: `check` returns once the segment has
    # actually arrived in the repository.
    _execute_sql(conn.clone(dbname="postgres"), "SELECT pg_switch_wal()")
    _pgbr(config, ["check"], interactive=False)


def create_update_safepoint(config):
    """Create a named restore point and make sure its WAL reaches the archive.

    Returns the marker name, or None if that could not be arranged - in which
    case the update goes ahead without a safety net rather than being blocked.
    """
    marker = UPDATE_MARK_PREFIX + arrow.now().format("YYYYMMDDHHmmss")
    try:
        _create_restore_point(config, marker)
    except Exception as ex:  # noqa: BLE001
        click.secho(
            f"Could not create a pgbackrest safepoint ({ex}); continuing "
            "without one.",
            fg="yellow",
        )
        return None
    return marker


def create_update_filestore_mark(config, marker):
    """Hardlink-copy the filestore next to itself, named after ``marker``.

    A rollback to ``marker`` swaps this copy back in, so attachments rewind
    together with the database. Returns the mark path, or None - then the
    update still goes ahead, and a rollback rewinds the database only.
    """
    from . import lib_filestore

    db_dir = lib_filestore.db_filestore_dir(config)
    try:
        if db_dir is None:
            raise RuntimeError("ODOO_FILES/DBNAME not configured")
        mark = lib_filestore.create_mark(db_dir, marker)
    except Exception as ex:  # noqa: BLE001
        click.secho(
            f"Could not create a filestore mark ({ex}). A rollback to "
            f"'{marker}' will rewind the DATABASE ONLY - attachments stay on "
            "the post-update state.",
            fg="yellow",
        )
        return None
    click.secho(f"Filestore mark set: {mark}", fg="green")
    return mark


def discard_update_filestore_marks(config):
    """After a good update: drop update marks and swapped-out filestores.

    Marks set by hand (`odoo pgbackrest mark`) are kept: the update did not
    make them, and somebody still means to jump back to them.

    Never raises - the update has succeeded, a leftover directory must not
    turn that into a failure (or, worse, into a rollback offer).
    """
    from . import lib_filestore

    db_dir = lib_filestore.db_filestore_dir(config)
    if db_dir is None:
        return
    try:
        removed = lib_filestore.discard_marks(
            db_dir, marker_prefix=UPDATE_MARK_PREFIX
        )
    except Exception as ex:  # noqa: BLE001
        click.secho(
            f"Could not remove old filestore marks next to {db_dir} ({ex}); "
            "remove them by hand to free the directory entries.",
            fg="yellow",
        )
        return
    for path in removed:
        click.secho(f"Removed filestore mark {path}", fg="yellow")


def _filestore_mark_for(config, target_name):
    """Path of the filestore mark for ``target_name`` if there is one."""
    from . import lib_filestore

    db_dir = lib_filestore.db_filestore_dir(config)
    if db_dir is None or not target_name:
        return None
    return lib_filestore.find_mark(db_dir, target_name)


def _rewind_filestore(config, target_name):
    """Swap the filestore mark for ``target_name`` in. Odoo must be down.

    Without a mark only the database was rewound; that is said loudly, since
    the result then has missing and orphaned attachments.
    """
    from . import lib_filestore

    db_dir = lib_filestore.db_filestore_dir(config)
    try:
        if db_dir is None:
            raise RuntimeError("ODOO_FILES/DBNAME not configured")
        failed = lib_filestore.restore_mark(db_dir, target_name)
    except Exception as ex:  # noqa: BLE001
        click.secho(
            f"FILESTORE NOT REWOUND: swapping in the mark for "
            f"'{target_name}' failed ({ex}). The database is on the restore "
            "point, the filestore is not - check the directories next to "
            f"{db_dir} before Odoo writes new attachments.",
            fg="red",
        )
        return False
    if failed is None:
        click.secho(
            f"FILESTORE NOT REWOUND: there is no filestore mark for "
            f"'{target_name}'. Only the database went back; attachments "
            "added by the update stay as orphans and attachments it removed "
            "are missing.",
            fg="red",
        )
        return False
    click.secho(
        f"Filestore rewound to '{target_name}'. The replaced filestore is "
        f"kept as {failed} until the next successful update.",
        fg="green",
    )
    return True


def offer_safepoint_rollback(ctx, config, marker, non_interactive):
    """On update failure, offer to roll back to the pre-update safepoint."""
    click.secho(
        f"\nUpdate failed. A pre-update restore point exists: '{marker}'.",
        fg="red",
    )
    manual = f"odoo pgbackrest restore --target-name {marker}"
    if non_interactive or not sys.stdin.isatty():
        click.secho(
            "Non-interactive run - not rewinding automatically. To roll the "
            f"database back later run:\n  {manual}",
            fg="yellow",
        )
        return
    if not click.confirm(
        f"Rewind the database to the pre-update state ('{marker}') now?",
        default=False,
    ):
        click.secho(f"Skipped. Roll back later with:\n  {manual}", fg="yellow")
        return
    config.force = True
    _perform_restore(ctx, config, None, None, marker)


# --------------------------------------------------------------------------- #
# Marks set by hand                                                            #
#                                                                              #
# The same safety net as the update guard, on demand: a named restore point   #
# plus a filestore mark, so database and attachments can later be rewound     #
# together with `odoo -f pgbackrest restore --target-name <name>`.            #
# --------------------------------------------------------------------------- #


def _marks_file(config):
    """Index of the marks set by hand, or None when the project has no run
    dir (only the case for configs built outside a project)."""
    run_dir = getattr(config, "HOST_RUN_DIR", None)
    if not run_dir:
        return None
    return Path(run_dir) / "pgbackrest" / "marks.json"


def read_marks(config):
    """Marks set by hand, oldest first: [{name, created, backup_label,
    filestore}]. An unreadable file counts as no marks."""
    path = _marks_file(config)
    if path is None:
        return []
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    return [m for m in data if isinstance(m, dict) and m.get("name")]


def _write_marks(config, marks):
    path = _marks_file(config)
    if path is None:
        raise click.ClickException("No project run dir - cannot store marks.")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(marks, indent=2))
    tmp.rename(path)


def _find_mark(config, name):
    return next((m for m in read_marks(config) if m["name"] == name), None)


def _newest_backup_label(config):
    """Label of the newest backup in the repository, or None.

    A restore to a named point has to start from a backup taken BEFORE that
    point - pgbackrest picks the newest backup by default and only selects
    one by itself for time targets. So the label is recorded with the mark.
    """
    rows = _list_backups(config)
    return rows[0][1] if rows else None


def create_manual_mark(config, name):
    """Restore point + filestore mark under ``name``, with writers stopped.

    Returns the recorded mark. Aborts if the restore point cannot be set; a
    missing filestore mark only warns (the mark then rewinds the database
    only, and says so in ``filestore``).
    """
    from .lib_control_with_docker import (
        start_update_blocking_roles,
        stop_update_blocking_roles,
    )

    _ensure_pgbackrest(config)
    if not MARK_NAME.match(name or ""):
        abort(
            f"Invalid mark name '{name}': use 1-63 letters, digits, '_' or '-'."
        )
    if name.startswith(UPDATE_MARK_PREFIX):
        abort(
            f"Names starting with '{UPDATE_MARK_PREFIX}' belong to the update "
            "guard and are removed after the next update - choose another."
        )
    if _find_mark(config, name):
        abort(f"A mark named '{name}' exists already.")
    backup_label = _newest_backup_label(config)
    if not backup_label:
        abort(
            "There is no backup in the repository yet - a restore point "
            "cannot be recovered to without one. Run `odoo pgbackrest backup` "
            "first."
        )

    # Same order as the update guard: writers down, then the restore point,
    # then the filestore mark. A file Odoo wrote or deleted in between would
    # otherwise be missing from, or orphaned in, the rewound state.
    stop_update_blocking_roles(config)
    try:
        try:
            _create_restore_point(config, name)
        except Exception as ex:  # noqa: BLE001
            abort(f"Could not set the restore point '{name}' ({ex}).")
        filestore = create_update_filestore_mark(config, name) is not None
    finally:
        start_update_blocking_roles(config)

    mark = {
        "name": name,
        "created": arrow.utcnow().isoformat(),
        "backup_label": backup_label,
        "filestore": filestore,
    }
    _write_marks(config, read_marks(config) + [mark])
    return mark


def drop_marks_after(config, name):
    """Forget every mark set after ``name`` and remove its filestore mark.

    After a restore to ``name`` postgres runs on a new timeline; restore
    points set later on the old one can no longer be reached.
    """
    from . import lib_filestore

    marks = read_marks(config)
    names = [m["name"] for m in marks]
    if name not in names:
        return []
    keep = marks[: names.index(name) + 1]
    dropped = marks[len(keep) :]
    db_dir = lib_filestore.db_filestore_dir(config)
    for mark in dropped:
        path = db_dir and lib_filestore.find_mark(db_dir, mark["name"])
        if path:
            shutil.rmtree(path, ignore_errors=True)
    _write_marks(config, keep)
    return [m["name"] for m in dropped]


def _remark_filestore(config, name):
    """Take the filestore mark for ``name`` again after it was swapped in,
    so the same mark can be jumped back to a second time."""
    from . import lib_filestore

    db_dir = lib_filestore.db_filestore_dir(config)
    try:
        lib_filestore.create_mark(db_dir, name)
    except Exception as ex:  # noqa: BLE001
        click.secho(
            f"Could not renew the filestore mark for '{name}' ({ex}); a "
            "second jump back to it rewinds the DATABASE ONLY.",
            fg="yellow",
        )
        return False
    return True


@pgbackrest.command(
    name="mark",
    help=(
        "Mark the current state: a named restore point plus a hardlink mark "
        "of the filestore. Rewind to it later with `odoo -f pgbackrest "
        "restore --target-name NAME`. Web, cron and queue workers stop for "
        "the few seconds this takes."
    ),
)
@click.argument("name", required=False, default=None)
@pass_config
def pgbackrest_mark(config, name):
    name = name or "mark_" + arrow.now().format("YYYYMMDDHHmmss")
    mark = create_manual_mark(config, name)
    # zCloud greps this exact line - keep its wording.
    click.secho(f"pgBackRest mark set: {mark['name']}", fg="green")
    if not mark["filestore"]:
        click.secho(
            "This mark rewinds the DATABASE ONLY - the filestore could not be "
            "marked (see above).",
            fg="red",
        )


@pgbackrest.command(
    name="marks",
    help="List the marks set with `odoo pgbackrest mark`, oldest first.",
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable.")
@pass_config
def pgbackrest_marks(config, as_json):
    marks = read_marks(config)
    if as_json:
        click.echo(json.dumps(marks))
        return
    if not marks:
        click.echo("No marks.")
        return
    for mark in marks:
        scope = (
            "database + filestore"
            if mark.get("filestore")
            else "database only"
        )
        click.echo(f"{mark['name']}  {mark.get('created', '?')}  {scope}")


# --------------------------------------------------------------------------- #
# Enrolment
#
# Getting a machine onto the backup server by hand means moving three files and
# a passphrase, and the passphrase is the one value that cannot be replaced
# later. Doing that over chat or copy-paste is exactly where it goes wrong.
#
# The flow mirrors `odoo offsite register`, which has been carrying the restic
# side for a while: the first call files a request, an admin approves it in the
# service's own screen, and the same call then collects everything. The
# credentials are handed out exactly once - a second call gets nothing.
# --------------------------------------------------------------------------- #
def _enroll_dir(config):
    """Where the client certificate lives - mounted into the sidecar."""
    from pathlib import Path

    d = Path(config.HOST_RUN_DIR) / "pgbackrest" / "cert"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _enroll_ssl_context(config):
    """TLS context for the enrolment service.

    Plain system trust: the service sits behind the same proxy as every other
    site and carries a publicly issued certificate, so there is a chain to
    verify against and nothing to pin.

    It used to be different. While the service answered with a self-issued
    certificate there was nothing to verify against on first contact, so the
    CA was fetched, pinned and its fingerprint printed - ssh's accept-new
    bargain. That step is gone, and with it the one instruction in the setup
    that people got wrong.

    PGBR_ENROLL_CA still allows pointing at an own CA file, for a service that
    is not reachable under a public name - a test instance, or a customer who
    runs their own.
    """
    import ssl

    own = (getattr(config, "PGBR_ENROLL_CA", "") or "").strip()
    if own:
        return ssl.create_default_context(cafile=own)
    return ssl.create_default_context()


def _enroll_call(config, method, path, payload=None):
    import json as _json
    import urllib.error
    import urllib.request

    base = (getattr(config, "PGBR_ENROLL_URL", "") or "").strip().rstrip("/")
    if not base:
        abort(
            "PGBR_ENROLL_URL is empty - the backup server's enrolment service "
            "is not configured."
        )
    data = _json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    try:
        with urllib.request.urlopen(
            req,
            timeout=30,
            context=_enroll_ssl_context(config),
        ) as resp:
            return _json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")
        abort(f"The enrolment service answered {exc.code}: {body[:300]}")
    except urllib.error.URLError as exc:
        abort(
            f"The enrolment service {base} is unreachable: {exc.reason}.\n"
            "It is only reachable over the zebroo VPN - is this machine in a "
            "VPN group together with the backup server?"
        )


@pgbackrest.command(
    name="envelope",
    help=(
        "Open an age envelope and print one field - the way to get a "
        "passphrase back. Works WITHOUT a bench: point it at an envelope "
        "file and an age key, which is what a real recovery looks like."
    ),
)
@click.option(
    "--file",
    "datei",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="the envelope itself (*.age)",
)
@click.option("--area", default=None, help="stanza; newest envelope wins")
@click.option(
    "--envelope-dir",
    "ordner",
    default=None,
    type=click.Path(exists=True, file_okay=False),
    help="where the envelopes are, when --area is used",
)
@click.option(
    "--age-key",
    "schluessel",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="the PRIVATE age key",
)
@click.option(
    "--bench-config",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="take key and envelope directory from a bench config",
)
@click.option(
    "--field",
    "feld",
    default="cipher_pass",
    help="which field to print (default: cipher_pass)",
)
@click.option(
    "--list-fields",
    "auflisten",
    is_flag=True,
    help="print the field NAMES only, no values",
)
@pass_config
def pgbackrest_envelope(
    config, datei, area, ordner, schluessel, bench_config, feld, auflisten
):
    """Den Umschlag oeffnen - der Weg, eine Passphrase zurueckzubekommen.

    Warum es diesen Befehl gibt: `open_envelope()` existierte schon, aber
    nur als Funktion, die der Pruefstand benutzt. Um von Hand an eine
    Passphrase zu kommen, musste man Python schreiben. Deshalb hat niemand den
    Umschlag als Ablageort betrachtet - und deshalb wurde die Passphrase
    zusaetzlich im Klartext an mehreren Stellen gehalten.

    Bewusst OHNE Pruefstand benutzbar: im Ernstfall ist der Pruefstand
    vielleicht das, was fehlt. Dann hat man den Schluessel aus dem Tresor, den
    Umschlag von irgendwo - aus dem Anhang am Projekt in hosting.zebroo.de,
    von der Backup-Maschine, aus dem Zweitbestand - und braucht sonst nichts.
    """
    if bench_config:
        with open(bench_config) as fh:
            bench = json.load(fh)
        schluessel = schluessel or bench.get("age_identity")
        ordner = ordner or bench.get("envelope_dir")

    if not datei:
        if not area:
            abort("entweder --file <umschlag.age> oder --area <bereich>")
        if not ordner:
            abort(
                "zu --area fehlt --envelope-dir (oder --bench-config, das "
                "beides mitbringt)"
            )
        datei = newest_envelope(ordner, area)
        if not datei:
            abort(f"in {ordner} liegt kein Umschlag fuer '{area}'")

    if not schluessel:
        abort(
            "es fehlt der private age-Schluessel: --age-key <datei> "
            "(auf dem Pruefstand /etc/pgbr-pruefstand/age.key, sonst aus "
            "1Password, Item 'Restic Repo Key assymetrische "
            "Verschluesselung Master Key')"
        )

    try:
        daten = open_envelope(schluessel, datei)
    except VerifyFailed as ex:
        abort(str(ex))

    if auflisten:
        # Nur die Namen. Wer wissen will, was drin ist, muss nicht alles
        # ausgeben lassen.
        for name in sorted(daten):
            click.echo(name)
        return

    if feld not in daten:
        abort(
            f"das Feld '{feld}' steht nicht im Umschlag. Vorhanden: "
            + ", ".join(sorted(daten))
        )

    # Roh auf stdout, ohne Zierrat: der Wert soll sich weiterverwenden
    # lassen. Und ohne Logzeile - ein Geheimnis gehoert in kein Protokoll.
    click.echo(daten[feld])


def _speichere_vorgabe(config, vorgabe):
    """Die vom Server gelieferte Aufbewahrung ablegen.

    Getrennt von PGBR_RETENTION_FULL, das der WUNSCH bleibt. Beim Rendern hat
    dieser Wert Vorrang (siehe pgbackrest/__after_compose.py).
    """
    from .tools import update_setting

    tage = str(vorgabe.get("full_days") or "").strip()
    typ = str(vorgabe.get("full_type") or "").strip()
    if not tage:
        return None
    update_setting(config, "PGBR_RETENTION_FULL_EFFECTIVE", tage)
    if typ:
        update_setting(config, "PGBR_RETENTION_TYPE_EFFECTIVE", typ)
    return tage


@pgbackrest.command(
    name="policy",
    help="Die vom Backup-Server vorgegebene Aufbewahrung holen und ablegen.",
)
@pass_config
def pgbackrest_policy(config):
    """Holt die geltende Aufbewahrung und schreibt sie in die Einstellungen.

    Warum es diesen Befehl braucht: die Aufbewahrung MUSS hier ausgefuehrt
    werden, weil nur diese Maschine backup.info entschluesseln kann -
    bestimmen soll sie aber der Server, dem die Platte gehoert. Bei der
    Anmeldung kommt die Vorgabe einmal mit; aendert der Server sie spaeter,
    erreicht das diese Maschine nur ueber diesen Abruf.
    """
    stanza = _stanza(config)
    token = (getattr(config, "PGBR_RETENTION_TOKEN", "") or "").strip()
    if not token:
        abort(
            "PGBR_RETENTION_TOKEN ist leer - dieser Bereich kann seine Vorgabe "
            "nicht erfragen.\n"
            "Bereiche, die vor dem 07.09.2026 angemeldet wurden, haben keinen "
            "Token; bis zur Neuanmeldung gilt PGBR_RETENTION_FULL als Wunsch."
        )

    antwort = _enroll_call(
        config, "GET", f"/api/retention?area={stanza}&token={token}"
    )
    vorgabe = antwort.get("retention") or {}
    tage = _speichere_vorgabe(config, vorgabe)
    if not tage:
        abort(f"Der Anmeldedienst hat keine Aufbewahrung geliefert: {antwort}")

    wunsch = (getattr(config, "PGBR_RETENTION_FULL", "") or "").strip()
    click.secho(f"Aufbewahrung laut Backup-Server: {tage} Tage", fg="green")
    if wunsch and wunsch != tage:
        click.secho(
            f"Der eigene Wunsch ({wunsch} Tage) weicht ab und wird NICHT "
            "verwendet - die Vorgabe des Servers gilt.",
            fg="yellow",
        )
    click.secho("Wirksam wird das mit `odoo reload`.", fg="green")


def _selbst_freigeben(config, state):
    """Die eigene Anfrage freigeben, gegen das Anmeldegeheimnis.

    Warum das ueberhaupt geht: zodoo ist oeffentlich, eine Anfrage kann jeder
    stellen. Freigeben kann sie nur, wer das Geheimnis kennt - und zusaetzlich
    das Abhol-Token DIESER Anfrage hat, das nur auf dieser Maschine liegt.
    Fremde Bereiche lassen sich damit also nicht durchwinken.

    Der Riegel davor faellt dabei nicht: freigeschaltet wird nur, wenn der
    Umschlag mit der Passphrase am Projekt in hosting.zebroo.de liegt. Laesst
    sich das Projekt nicht bestimmen, bleibt die Anfrage offen und die Antwort
    sagt, was auf dem Backup-Server zu tun ist.
    """
    if not state.get("token"):
        # Ohne Token ist der Beweis weg, dass diese Anfrage von dieser
        # Maschine stammt - und genau darauf besteht der Dienst. Fehlversuche
        # zaehlt er, also gar nicht erst hinschicken.
        abort(
            "This machine has no pickup token for the request any more "
            "(enroll.json was lost, or the request was filed elsewhere). "
            "Approving needs it; an admin has to take it from here."
        )
    secret = click.prompt(
        "Enrolment secret (Zebroo)",
        hide_input=True,
        default="",
        show_default=False,
    ).strip()
    if not secret:
        abort("No secret entered - nothing was approved.")
    answer = _enroll_call(
        config,
        "POST",
        "/api/approve",
        {
            "request_id": state["request_id"],
            "token": state["token"],
            "secret": secret,
        },
    )
    note = answer.get("note") or ""
    if answer.get("status") == "approved":
        click.secho("Approved on the spot. " + note, fg="green")
        return True
    # Angelegt, aber ohne Zweitschrift der Passphrase - das ist kein Fehler
    # dieser Maschine, aber sie bekommt eben auch nichts.
    click.secho(note or f"Not approved: {answer}", fg="yellow")
    return False


@pgbackrest.command(
    name="register",
    help=(
        "Request a stanza on the backup server and collect the credentials. "
        "The first call files a request; someone approves it - in the mask, "
        "on the backup server (`pgbackrest-enroll approve`), or here with "
        "--approve and the enrolment secret. Calling it again once approved "
        "writes certificate and passphrase into place."
    ),
)
@click.option(
    "--name",
    default=None,
    help="Stanza name (default: the project name).",
)
@click.option("--note", default="", help="Note for the admin.")
@click.option(
    "--approve",
    is_flag=True,
    default=False,
    help=(
        "Approve the request right here, against the enrolment secret - "
        "instead of waiting for someone to open the mask. Asks for the "
        "secret; only Zebroo has it."
    ),
)
@pass_config
def pgbackrest_register(config, name, note, approve):
    import json as _json
    import socket

    from .tools import update_setting

    stanza = (name or _stanza(config)).strip().lower()
    if not re.match(r"^[a-z][a-z0-9_-]{1,40}$", stanza):
        abort(
            f"'{stanza}' is not a usable stanza name. Allowed: a-z, 0-9, _ and "
            "-, starting with a letter, 2-41 characters. Pass one with --name."
        )
    cdir = _enroll_dir(config)
    ca_file = cdir / "ca.crt"
    state_file = cdir / "enroll.json"

    state = _json.loads(state_file.read_text()) if state_file.exists() else {}

    if state.get("stanza") != stanza or not state.get("request_id"):
        answer = _enroll_call(
            config,
            "POST",
            "/api/request",
            {
                "area": stanza,
                "hostname": socket.gethostname(),
                "project": config.project_name,
                "note": note,
            },
        )
        state = {
            "stanza": stanza,
            "request_id": answer["request_id"],
            "token": answer.get("pickup_token", state.get("token", "")),
        }
        state_file.write_text(_json.dumps(state, indent=2))
        state_file.chmod(0o600)
        click.secho(
            f"Stanza '{stanza}' requested (request {state['request_id']}).",
            fg="green",
        )
        if not approve:
            click.secho(
                f"{answer.get('note', '')}\n"
                "Run the same command again once it has been approved - or "
                "with --approve, and approve it here.",
                fg="green",
            )
            return
        # Mit --approve geht es in einem Zug weiter: freigeben und die
        # Zugangsdaten gleich abholen.
        if not _selbst_freigeben(config, state):
            return
    elif approve:
        # Zweiter Aufruf, die Anfrage liegt schon. Sie noch einmal freizugeben
        # ist harmlos - der Dienst antwortet dann mit dem Zustand, den sie
        # ohnehin hat.
        _selbst_freigeben(config, state)

    answer = _enroll_call(
        config,
        "GET",
        f"/api/status?request_id={state['request_id']}&token={state['token']}",
    )
    status = answer.get("status")
    if status == "pending":
        click.secho(
            f"Request {state['request_id']} for '{stanza}' is still awaiting "
            "approval."
            + (f"\n{answer['note']}" if answer.get("note") else ""),
            fg="yellow",
        )
        return
    if status == "rejected":
        state_file.unlink(missing_ok=True)
        abort(f"The request for '{stanza}' was rejected.")
    if status == "delivered":
        abort(
            "The credentials have already been collected - the server hands "
            "them out exactly once. The passphrase is in 1Password; copy it "
            "and the certificate from there into PGBR_CIPHER_PASS and "
            f"{cdir}."
        )
    if status != "approved":
        abort(f"Unexpected answer from the enrolment service: {answer}")

    # Erst loeschen, dann schreiben.
    #
    # Nach dem ersten Start gehoeren diese Dateien dem pgbackrest-Benutzer im
    # Container (der entrypoint schreibt den Besitz um, weil pgBackRest einen
    # fremden Schluessel ablehnt). Dieser Befehl laeuft als Betriebsbenutzer
    # und koennte eine 0600-Datei, die ihm nicht mehr gehoert, nicht
    # ueberschreiben -- wohl aber im eigenen Verzeichnis ersetzen. Ohne das
    # scheitert jede erneute Anmeldung mit "Permission denied".
    def _schreibe(name, inhalt, modus):
        ziel = cdir / name
        ziel.unlink(missing_ok=True)
        ziel.write_text(inhalt)
        ziel.chmod(modus)

    if answer.get("ca_cert"):
        _schreibe("ca.crt", answer["ca_cert"], 0o644)
    _schreibe("client.crt", answer["client_cert"], 0o644)
    # pgBackRest refuses a key that others can read, and it is right to.
    _schreibe("client.key", answer["client_key"], 0o600)

    update_setting(config, "PGBR_STANZA", answer["stanza"])
    update_setting(config, "PGBR_REPO_HOST", answer["repo_host"])
    update_setting(config, "PGBR_REPO_HOST_PORT", str(answer["repo_port"]))
    update_setting(config, "PGBR_CIPHER_TYPE", answer["cipher_type"])
    update_setting(config, "PGBR_CIPHER_PASS", answer["cipher_pass"])
    # The repository is over there, so this machine backs up from itself into
    # it - it does not serve one.
    update_setting(config, "PGBR_BACKUP_FROM", "here")
    update_setting(config, "RUN_PGBACKREST", "1")

    # Die Aufbewahrung bestimmt der Server. Der Token berechtigt dazu, die
    # EIGENE Vorgabe spaeter erneut zu erfragen - eine Aenderung dort erreicht
    # diese Maschine sonst nie.
    if answer.get("retention_token"):
        update_setting(
            config, "PGBR_RETENTION_TOKEN", answer["retention_token"]
        )
    _speichere_vorgabe(config, answer.get("retention") or {})

    # Second stream: the filestore goes to the write-only receiver. One
    # approval covers both, so the answer carries both - and a machine that
    # only backs up its database is a machine whose restore is missing every
    # attachment.
    #
    # The upload password is replaceable (`wo-area passwd`); it decides who may
    # upload and decrypts nothing. What must not be lost is the PRIVATE age key
    # in the vault, and that is not created here - the recipient below is the
    # public half, which is why it may sit in a settings file.
    if answer.get("wo_url"):
        update_setting(config, "OFFSITE_WO_URL", answer["wo_url"])
        update_setting(config, "OFFSITE_REST_USER", answer["wo_user"])
        update_setting(config, "OFFSITE_REST_PASSWORD", answer["wo_password"])
        recipient = answer.get("wo_recipient") or ""
        if recipient:
            update_setting(config, "OFFSITE_WO_RECIPIENT", recipient)
            update_setting(config, "RUN_OFFSITE", "1")
        else:
            # Without a public key the filestore run would upload plaintext.
            # Better to leave the stream off and say so than to enable
            # something that quietly ships attachments in the clear.
            click.secho(
                "The backup server did not supply a public age key for the "
                "filestore. The filestore stream stays OFF - switching it on "
                "without a key would upload attachments unencrypted. Ask for "
                "wo-recipient.pub on the backup server, then run this again.",
                fg="red",
            )

    # The request is finished; leaving its state behind would look like an
    # open request forever.
    state_file.unlink(missing_ok=True)

    click.secho(
        f"Stanza '{stanza}' is set up and written to the settings"
        + (", filestore stream included.\n" if answer.get("wo_url") else ".\n")
        + "The passphrase is now in the settings of this project AND in "
        "1Password - it cannot be recovered from the backup server, which "
        "only ever stores ciphertext.\n\n"
        "Next:  odoo reload && odoo up -d && odoo pgbackrest check",
        fg="green",
    )
