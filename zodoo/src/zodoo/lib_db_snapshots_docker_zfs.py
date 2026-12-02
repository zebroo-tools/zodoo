"""
ZFS snapshots for Docker postgres volumes.

Supports two setups:
  A) /var/lib/docker/volumes is its own ZFS dataset (e.g. pool/docker/volumes)
  B) /var/lib/docker is a ZFS dataset (e.g. tank1/docker) and volumes/ is
     just a subdirectory — individual volumes are promoted to child datasets
     with explicit mountpoints.

In case B the ZFS dataset name becomes <pool>/<postgresname> and the
mountpoint is set explicitly to /var/lib/docker/volumes/<postgresname>.

The filestore directory of the database becomes a dataset the same way, so
that one atomic `zfs snapshot` covers database and attachments. Postgres
keeps running during the snapshot (CHECKPOINT first); a restore stops it
immediately, swaps the datasets for clones and starts it again - postgres
then runs the same crash recovery as after a power cut.
"""

import inquirer
import time
import uuid
from .tools import abort
from operator import itemgetter
import subprocess
import arrow
import sys
import click
from .tools import __dc, __dc_out
from .tools import search_env_path, __get_postgres_volume_name, root_cmd
from .tools import run_root_cmd
from pathlib import Path
from .tools import abort
from .tools import get_volume_fullpath
from .tools import rsync_progress_param
from .lib_filestore import COMMON_DIR_NAME, _filestore_dir

HOWTO_PREPARE = """

Works if /var/lib/docker itself sits on a ZFS dataset.
Individual postgres volumes (and the filestore directory of the database,
if it is on ZFS) are promoted to child ZFS datasets automatically on first
snapshot (odoo snapshot save).

No extra preparation needed beyond having /var/lib/docker on ZFS.

"""


# make_snapshot() takes stop=; without it the snapshot is taken online.
SUPPORTS_ONLINE = True


def docker_volume_path():
    return "/var/lib/docker/volumes"


try:
    zfs = search_env_path("zfs")
except Exception:
    zfs = None


class NotZFS(Exception):
    def __init__(self, msg, poolname):
        super().__init__(msg)
        self.poolname = poolname


def unify(text):
    while "\t" in text:
        text = text.replace("\t", " ")
    while "  " in text:
        text = text.replace("  ", " ")
    return text


def _is_zfs_path(path):
    """
    path e.g. tankdocker/volumes/postgres1
    """
    if not zfs:
        # zfs not installed (e.g. macOS). Skip — otherwise `sudo` with an
        # empty argv[1] prompts for the user's password, which hangs
        # non-interactive test runs.
        return False
    try:
        subprocess.check_output(
            root_cmd(zfs, "list", str(path)),
            encoding="utf8",
            stderr=subprocess.DEVNULL,  # ignore output of 'no datasets available'
        ).strip().splitlines()[1:]
        return True
    except subprocess.CalledProcessError:
        return False


def _path_exists(path):
    """Path.exists() as root.

    /var/lib/docker is mode 710 root on a stock Docker install, so a normal
    project user gets PermissionError on anything below it.
    """
    return subprocess.call(root_cmd("test", "-e", path)) == 0


def _get_path(config):
    return get_volume_fullpath(__get_postgres_volume_name(config))


CACHE_ZFS_PATH = None


def _get_zfs_mountpoint(zfs_dataset):
    """Return the mountpoint of a ZFS dataset."""
    return subprocess.check_output(
        root_cmd(zfs, "get", "-H", "-o", "value", "mountpoint", zfs_dataset),
        encoding="utf8",
    ).strip()


def _get_zfs_pool_or_zfs_parent(path):
    """The dataset that holds ``path``; NotZFS if it is not on ZFS.

    Runs findmnt via root_cmd: /var/lib/docker is mode 710 root on a stock
    Docker install, so a normal project user cannot stat volumes/ below it.
    """
    try:
        out = subprocess.check_output(
            root_cmd(
                "findmnt", "--noheadings", "--target", path, "--output", "SOURCE,FSTYPE"
            ),
            encoding="utf8",
        ).split()
    except subprocess.CalledProcessError:
        raise NotZFS(f"No zfs pool found for {path}", path)
    if len(out) < 2 or out[1] != "zfs":
        raise NotZFS(f"No zfs pool found for {path}", path)
    return out[0]


def _get_zfs_path(config):
    """
    Takes the postgresname and translates to the ZFS dataset name.

    Handles both setups:
      - /var/lib/docker/volumes is its own ZFS dataset
        → pool/volumes/<postgresname>
      - /var/lib/docker is the ZFS dataset (volumes/ is a plain dir)
        → pool/docker/<postgresname>  (with explicit mountpoint)
    """
    global CACHE_ZFS_PATH
    if CACHE_ZFS_PATH is None:
        PATH = docker_volume_path()
        postgresname = __get_postgres_volume_name(config)
        zfspool = _get_zfs_pool_or_zfs_parent(PATH)

        CACHE_ZFS_PATH = str(Path(zfspool) / postgresname)
    return CACHE_ZFS_PATH


def _get_next_snapshotpath(config):
    counter = 0
    while True:
        path = _get_zfs_path(config)
        path = str(path) + f".{counter}"
        if not __is_zfs_fs(path):
            break
        counter += 1
    return path


def _get_possible_snapshot_paths(config):
    """
    :param path: root path
    """
    postgresvolume = __get_postgres_volume_name(config)
    base_path = _get_zfs_path(config)
    if not __is_zfs_fs(Path(base_path).parent):
        abort(f"Not a zfs path: {base_path}")
    snaps = [
        x
        for x in subprocess.check_output(
            [zfs, "list", "-t", "snapshot", "-o", "name"], encoding="utf8"
        ).splitlines()[1:]
    ]

    def matches(path):
        return (
            "/" + postgresvolume + "." in path
            or "/" + postgresvolume + "@" in path
        )

    snaps = list(filter(matches, snaps))
    yield from snaps


def __get_snapshots(config):
    path = _get_path(config)
    try:
        return _get_snapshots(config)
    except NotZFS:
        abort(f"Path {path} is not a zfs.")


def _get_snapshots(config):
    def _get_snaps():
        for path in _get_possible_snapshot_paths(config):
            if "@" not in path:
                continue
            snapshotname = unify(path.split(" "))[0]
            creation = unify(
                subprocess.check_output(
                    root_cmd(zfs, "get", "-p", "creation", snapshotname),
                    encoding="utf8",
                )
                .strip()
                .splitlines()[1]
            )
            _, _, timestamp, _ = creation.split(" ")
            timestamp = arrow.get(int(timestamp)).datetime
            info = {}
            info["date"] = timestamp
            info["fullpath"] = snapshotname
            info["name"] = snapshotname.split("@")[1]
            info["path"] = snapshotname.split("/")[-1]
            yield info

    yield from sorted(_get_snaps(), key=lambda x: x["date"], reverse=True)


def __is_zfs_fs(path_zfs):
    path_zfs = str(path_zfs)
    assert " " not in path_zfs
    return _is_zfs_path(path_zfs)


def assert_environment(config):
    pass


def _turn_into_dataset(fullpath, fullpath_zfs):
    """
    Makes a zfs dataset out of a directory: the content is moved aside, the
    dataset is created with the directory as explicit mountpoint and the
    content is copied back. Does nothing if the dataset already exists.

    The explicit mountpoint makes it work even when the parent directory is
    not its own ZFS dataset.
    """
    zfs = search_env_path("zfs")
    fullpath = Path(fullpath)
    if __is_zfs_fs(fullpath_zfs):
        # is zfs - do nothing
        return

    filename = fullpath.parent / f".tmp_{uuid.uuid4().hex}"
    if _path_exists(filename):
        raise Exception(f"Path {filename} should not exist.")
    if not _path_exists(fullpath):
        abort(f"{fullpath} does not exist.")

    # The directories belong to root (docker volumes) or to another user, so
    # moving them aside needs root as well.
    subprocess.check_call(root_cmd("mv", fullpath, filename))
    try:
        subprocess.check_output(
            root_cmd(
                zfs,
                "create",
                "-o",
                f"mountpoint={fullpath}",
                # xattr=sa keeps extended attributes in the dnode instead of a
                # hidden directory per file; docker sets xattrs on volume dirs
                # and the dir based default costs additional IOs for each of
                # them. acltype=posixacl belongs to it.
                "-o",
                "xattr=sa",
                "-o",
                "acltype=posixacl",
                fullpath_zfs,
            )
        )
        click.secho(
            "\n"
            "!!! WARNING - DO NOT INTERRUPT !!!\n"
            "!!! Files are being copied back - aborting will cause DATA LOSS !!!\n"
            "\n",
            fg="red",
            bold=True,
        )
        click.secho(
            f"Writing back the files to original position: from {filename}/ to {fullpath}/"
        )
        subprocess.check_call(
            root_cmd(
                "rsync",
                str(filename) + "/",
                str(fullpath) + "/",
                "-ar",
                rsync_progress_param(),
            )
        )
    finally:
        subprocess.check_call(root_cmd("rm", "-Rf", filename))


def _turn_into_subvolume(config):
    """Makes a zfs dataset out of the postgres volume."""
    if config.NAMED_ODOO_POSTGRES_VOLUME:
        abort("Not compatible with NAMED_ODOO_POSTGRES_VOLUME by now.")
    fullpath = _get_path(config)
    if not __is_zfs_fs(_get_zfs_path(config)) and not _path_exists(fullpath):
        abort(
            f"{fullpath} does not exist. Did you start postgres? (odoo up -d)"
        )
    _turn_into_dataset(fullpath, _get_zfs_path(config))


# --------------------------------------------------------------------------- #
# filestore                                                                    #
# --------------------------------------------------------------------------- #


def _filestore_path(config):
    """Directory of the database's filestore on the host, or None."""
    files_dir = _filestore_dir(config)
    if not files_dir or not config.dbname:
        return None
    return files_dir / config.dbname


def _zfs_dataset_of(path):
    """The ZFS dataset that holds ``path``, or None if it is not on ZFS."""
    try:
        out = subprocess.check_output(
            [
                "findmnt",
                "--noheadings",
                "--target",
                str(path),
                "--output",
                "SOURCE,FSTYPE",
            ],
            encoding="utf8",
        ).split()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    if len(out) < 2 or out[1] != "zfs":
        return None
    return out[0]


def _filestore_zfs_path(config):
    """
    Name of the ZFS dataset for the filestore of the database: a child of the
    dataset that holds the filestore directory, with an explicit mountpoint
    (like the postgres volume).
    """
    path = _filestore_path(config)
    parent_dataset = _zfs_dataset_of(path.parent)
    if not parent_dataset:
        return None
    return f"{parent_dataset}/{config.project_name}_filestore_{config.dbname}"


def _filestore_skip_reason(config):
    """
    Why the filestore cannot be part of the snapshot, or None if it can.

    A filestore that lives in the shared pool ``_common`` is left out: the
    pool belongs to all instances of the host and only grows, so rolling it
    back would hit the other instances, and a dataset boundary inside the pool
    would break the hardlinks the pool is made of.
    """
    path = _filestore_path(config)
    if path is None:
        return "no filestore configured (ODOO_FILES / DBNAME empty)"
    if path.is_symlink():
        return (
            f"{path} is a symlink to the shared pool {COMMON_DIR_NAME}; "
            "the pool only grows, so the snapshot covers the database only"
        )
    if config.ODOO_FILES_COMMON:
        return (
            f"ODOO_FILES_COMMON is on: {path} is hardlinked into the shared "
            f"pool {COMMON_DIR_NAME}; a dataset of its own would break the "
            "hardlinks, so the snapshot covers the database only"
        )
    if not path.exists():
        return f"{path} does not exist"
    if not _filestore_zfs_path(config):
        return f"{path} is not on ZFS"
    return None


def _snapshot_datasets(config):
    """
    The datasets that make up one snapshot: postgres always, the filestore if
    possible. Prints the reason when the filestore is left out.
    """
    datasets = [(_get_zfs_path(config), _get_path(config))]
    reason = _filestore_skip_reason(config)
    if reason:
        click.secho(
            f"Filestore not included in the snapshot: {reason}", fg="yellow"
        )
    else:
        datasets.append((_filestore_zfs_path(config), _filestore_path(config)))
    return datasets


# --------------------------------------------------------------------------- #
# services                                                                     #
# --------------------------------------------------------------------------- #


def _volume_sources(service):
    for volume in service.get("volumes") or []:
        if isinstance(volume, dict):
            source = volume.get("source")
        else:
            source = str(volume).split(":")[0]
        if source:
            yield str(source).rstrip("/")


def _services_mounting(config, sources):
    """
    Running services that mount one of ``sources`` (volume names or host
    paths). They keep the old dataset mounted when a dataset is swapped, so
    they have to be stopped and started around it.
    """
    import yaml

    sources = {str(x).rstrip("/") for x in sources}
    compose = yaml.safe_load(config.files["docker_compose"].read_text())
    running = set(
        __dc_out(config, ["ps", "--services", "--status", "running"]).split()
    )
    return sorted(
        name
        for name, service in (compose.get("services") or {}).items()
        if name in running and sources & set(_volume_sources(service))
    )


def _postgres_services(config):
    """postgres plus every running service that mounts its volume (pgbackrest)."""
    services = _services_mounting(config, ["odoo_postgres_volume"])
    return ["postgres"] + [x for x in services if x != "postgres"]


def _filestore_services(config):
    files = config.ODOO_FILES
    if not files:
        return []
    return _services_mounting(config, [files, "${ODOO_FILES}", "$ODOO_FILES"])


# --------------------------------------------------------------------------- #
# postgres                                                                     #
# --------------------------------------------------------------------------- #


def _psql(config, *statements, capture=False):
    """
    Run statements with psql inside the postgres container as the postgres
    superuser (local socket). Every statement gets its own -c, so commands
    that refuse to run in a transaction block (ALTER SYSTEM) work.
    """
    cmd = [
        "exec",
        "-T",
        "--user",
        "postgres",
        "postgres",
        "psql",
        "-X",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        "postgres",
        "-tA",
    ]
    for statement in statements:
        cmd += ["-c", statement]
    if capture:
        return __dc_out(config, cmd)
    return __dc(config, cmd)


def _checkpoint(config):
    """
    Flush all dirty buffers. The snapshot is crash consistent anyway; the
    checkpoint only keeps the WAL to replay on restore short.
    """
    started = time.monotonic()
    _psql(config, "CHECKPOINT")
    click.secho(f"CHECKPOINT done in {time.monotonic() - started:.1f}s")


def _zfs_snapshot(names):
    """
    One `zfs snapshot` for all names: ZFS takes them atomically, as long as
    the datasets are in the same pool. Datasets of different pools get one
    call per pool, which is no longer atomic.
    """
    zfs = search_env_path("zfs")
    pools = {}
    for name in names:
        pools.setdefault(name.split("/")[0], []).append(name)
    if len(pools) > 1:
        click.secho(
            "Postgres and filestore are in different ZFS pools - the snapshot "
            "is taken per pool and is not atomic across both.",
            fg="yellow",
        )
    for pool_names in pools.values():
        subprocess.check_call(root_cmd(zfs, "snapshot", *pool_names))


def _destroy_existing(config, datasets, name):
    """Remove snapshots of the same name, after asking (unless --force)."""
    zfs = search_env_path("zfs")
    existing = [
        f"{dataset}@{name}"
        for dataset, _ in datasets
        if __is_zfs_fs(f"{dataset}@{name}")
    ]
    if not existing:
        return
    if not config.force:
        answer = inquirer.prompt(
            [
                inquirer.Confirm(
                    "continue",
                    message=("Snapshot already exists - overwrite?"),
                )
            ]
        )
        if not answer["continue"]:
            sys.exit(-1)
    for snapshot in existing:
        subprocess.check_call(root_cmd(zfs, "destroy", snapshot))


def make_snapshot(ctx, config, name, stop=False):
    """
    Default (online): CHECKPOINT in the running postgres, then one atomic
    `zfs snapshot` of the postgres and the filestore dataset. Postgres keeps
    serving; the snapshot is crash consistent like a power cut, which postgres
    recovers from on start.

    stop=True: the previous way - postgres is stopped for the snapshot.

    The first snapshot turns the postgres volume and the filestore directory
    into datasets. That moves the data, so the services using them are
    stopped once for it.
    """
    assert " " not in name
    assert "@" not in name and "/" not in name

    stopped = []
    if stop:
        __dc(config, ["stop", "-t", "0"] + ["postgres"])
        stopped.append("postgres")

    datasets = _snapshot_datasets(config)
    to_convert = [x for x in datasets if not __is_zfs_fs(x[0])]
    if to_convert:
        services = []
        if any(x[0] == _get_zfs_path(config) for x in to_convert):
            services += _postgres_services(config)
        if any(x[0] != _get_zfs_path(config) for x in to_convert):
            services += _filestore_services(config)
        services = [x for x in dict.fromkeys(services) if x not in stopped]
        click.secho(
            "First snapshot: turning "
            + ", ".join(str(x[1]) for x in to_convert)
            + " into ZFS datasets. Stopping "
            + (", ".join(services) or "nothing")
            + " once for it.",
            fg="yellow",
        )
        if services:
            __dc(config, ["stop"] + services)
        stopped += services

    # Bring stopped services back up even if a step fails, so a failed save
    # does not leave the instance down.
    try:
        for dataset, path in to_convert:
            if dataset == _get_zfs_path(config):
                _turn_into_subvolume(config)
            else:
                _turn_into_dataset(path, dataset)

        _destroy_existing(config, datasets, name)

        if "postgres" not in stopped:
            _checkpoint(config)
        started = time.monotonic()
        _zfs_snapshot([f"{dataset}@{name}" for dataset, _ in datasets])
        click.secho(f"zfs snapshot done in {time.monotonic() - started:.2f}s")
    finally:
        if stopped:
            __dc(config, ["up", "-d"] + stopped)
    return name


def remount(config):
    zfs_full_path = _get_zfs_path(config)
    zfs = search_env_path("zfs")
    subprocess.check_call(
        root_cmd(zfs, "mount", zfs_full_path),
    )


def _try_umount(config):
    zfs_full_path = _get_zfs_path(config)
    umount = search_env_path("umount")
    try:
        subprocess.check_call(
            root_cmd(umount, zfs_full_path),
        )
    except subprocess.CalledProcessError:
        click.secho(
            f"Could not umount {zfs_full_path}. Perhaps not a problem.",
            fg="yellow",
        )


def _find_snapshot(dataset, name):
    """
    Full name of snapshot ``name`` of ``dataset``. After a restore the old
    dataset lives on as ``<dataset>.<n>`` and keeps its snapshots, so those
    count as well; the current dataset wins.
    """
    snaps = subprocess.check_output(
        root_cmd(zfs, "list", "-H", "-t", "snapshot", "-o", "name"),
        encoding="utf8",
    ).splitlines()
    candidates = []
    for snap in snaps:
        snap_dataset, _, snap_name = snap.strip().partition("@")
        if snap_name != name:
            continue
        if snap_dataset == dataset:
            return snap.strip()
        suffix = snap_dataset[len(dataset) + 1 :]
        if snap_dataset.startswith(dataset + ".") and suffix.isdigit():
            candidates.append(snap.strip())
    return candidates[0] if candidates else None


def _next_dataset_name(dataset):
    counter = 0
    while __is_zfs_fs(f"{dataset}.{counter}"):
        counter += 1
    return f"{dataset}.{counter}"


def _zfs_unmount(dataset):
    try:
        subprocess.check_call(
            root_cmd(zfs, "unmount", dataset), stderr=subprocess.DEVNULL
        )
    except subprocess.CalledProcessError:
        click.secho(
            f"Could not unmount {dataset}. Perhaps not a problem.",
            fg="yellow",
        )


def _rollback_dataset(dataset, mountpoint, snapshot):
    """
    Swap ``dataset`` for a clone of ``snapshot``: the current dataset is kept
    as ``<dataset>.<n>`` (so later snapshots survive), the clone takes over
    name and mountpoint.
    """
    if __is_zfs_fs(dataset):
        renamed = _next_dataset_name(dataset)
        _zfs_unmount(dataset)
        subprocess.check_call(root_cmd(zfs, "rename", dataset, renamed))
        # prevent renamed dataset from claiming the same mountpoint
        subprocess.check_call(root_cmd(zfs, "set", "canmount=noauto", renamed))
        _zfs_unmount(renamed)
        # zfs rename takes the snapshots of the dataset along.
        if snapshot.startswith(f"{dataset}@"):
            snapshot = f"{renamed}@{snapshot.split('@', 1)[1]}"
    cmd = root_cmd(
        zfs, "clone", "-o", f"mountpoint={mountpoint}", snapshot, dataset
    )
    click.secho(" ".join(map(str, cmd)), fg="yellow")
    subprocess.check_call(cmd)


# --------------------------------------------------------------------------- #
# pgBackRest timeline switch                                                   #
# --------------------------------------------------------------------------- #

RECOVERY_MARK = "# zodoo snapshot restore: timeline switch"


def recovery_settings(auto_conf, stanza):
    """
    postgresql.auto.conf for the first start after a rollback with
    pgBackRest.

    The rolled back cluster would continue on its old timeline and push WAL
    segment names that are already in the archive with other content;
    archive-push then fails with "already exists ... with a different
    checksum". A promotion out of archive recovery moves the cluster to a new
    timeline. The restore_command only fetches *.history files - postgres
    needs them to pick a timeline id that is not taken yet - and refuses
    everything else, so the WAL comes from pg_wal of the snapshot and no
    recovery target is involved.
    """
    lines = [
        line
        for line in auto_conf.splitlines()
        if line.strip() != RECOVERY_MARK
        and not line.strip().startswith(("restore_command", "recovery_target"))
    ]
    restore_command = (
        "case %f in *.history) "
        f'pgbackrest --stanza={stanza} archive-get %f "%p";; '
        "*) exit 1;; esac"
    )
    lines += [
        RECOVERY_MARK,
        f"restore_command = '{restore_command}'",
        "recovery_target_action = 'promote'",
    ]
    return "\n".join(lines) + "\n"


def _pgdata(config):
    return _get_path(config) / "_data" / "pgdata"


def _prepare_timeline_switch(config):
    from .lib_pgbackrest import _stanza

    pgdata = _pgdata(config)
    auto_conf = pgdata / "postgresql.auto.conf"
    current = run_root_cmd(["cat", auto_conf], capture=True).decode("utf8")
    content = recovery_settings(current, _stanza(config))
    subprocess.check_call(
        root_cmd(
            "sh", "-c", 'printf "%s" "$1" > "$2"', "sh", content, auto_conf
        )
    )
    signal = pgdata / "recovery.signal"
    subprocess.check_call(root_cmd("touch", signal))
    subprocess.check_call(root_cmd("chown", "999:999", signal, auto_conf))


def _finish_timeline_switch(config):
    """
    Wait for the promotion, remove the recovery settings again and prove with
    `pgbackrest check` that archiving works on the new timeline.
    """
    from .lib_pgbackrest import _pgbr, _wait_until_promoted

    if not _wait_until_promoted(config):
        abort(
            "Postgres did not leave recovery after the restore - check "
            "`odoo logs postgres`."
        )
    _psql(
        config,
        "ALTER SYSTEM RESET restore_command",
        "ALTER SYSTEM RESET recovery_target_action",
        "SELECT pg_reload_conf()",
    )
    timeline = _psql(
        config,
        "SELECT timeline_id FROM pg_control_checkpoint()",
        capture=True,
    ).strip()
    click.secho(f"Postgres runs on timeline {timeline}.", fg="green")
    _pgbr(config, ["check"])
    click.secho("pgbackrest check is green.", fg="green")


def restore(ctx, config, name):
    """
    Immediate stop of postgres (and of the services that mount the
    datasets), swap the datasets for clones of the snapshot, start. Postgres
    runs crash recovery from the snapshot. With pgBackRest the first start
    goes through a promotion to a new timeline, so archiving keeps working.
    """
    if not name:
        return

    assert "@" not in name
    assert "/" not in name

    pg_dataset = _get_zfs_path(config)
    pg_snapshot = _find_snapshot(pg_dataset, name)
    if not pg_snapshot:
        abort(f"Snapshot {name} does not exist.")
    swaps = [(pg_dataset, _get_path(config), pg_snapshot)]

    services = _postgres_services(config)
    if not _filestore_skip_reason(config):
        fs_dataset = _filestore_zfs_path(config)
        fs_snapshot = __is_zfs_fs(fs_dataset) and _find_snapshot(
            fs_dataset, name
        )
        if fs_snapshot:
            swaps.append((fs_dataset, _filestore_path(config), fs_snapshot))
            services += _filestore_services(config)
        else:
            click.secho(
                f"Snapshot {name} has no filestore part - the filestore stays "
                "as it is.",
                fg="yellow",
            )

    started = time.monotonic()
    services = list(dict.fromkeys(services))
    # -t 0: postgres is killed like on a power cut. The snapshot is replaced
    # anyway, a clean shutdown would only cost time.
    __dc(config, ["stop", "-t", "0"] + services)
    __dc(config, ["rm", "-f"] + services)
    for dataset, mountpoint, snapshot in swaps:
        _rollback_dataset(dataset, mountpoint, snapshot)

    pgbackrest = bool(config.run_pgbackrest)
    if pgbackrest:
        _prepare_timeline_switch(config)
    __dc(config, ["up", "-d"] + services)
    if pgbackrest:
        _finish_timeline_switch(config)
    click.secho(
        f"Restored {name} in {time.monotonic() - started:.1f}s.", fg="green"
    )


def _get_zfs_path_for_snap_name(config, snap_name):
    for path in _get_possible_snapshot_paths(config):
        if path.split("@")[-1] == snap_name:
            return path
    abort(f"Could not find snapshot with name {snap_name}")


def remove(config, snapshot):
    zfs = search_env_path("zfs")
    snapshots = __get_snapshots(config)
    if isinstance(snapshot, str):
        snapshots = [x for x in snapshots if x["name"] == snapshot]
        if not snapshots:
            click.secho(f"Snapshot {snapshot} not found!", fg="red")
            sys.exit(-1)
        snapshot = snapshots[0]
    if snapshot["fullpath"] in map(itemgetter("fullpath"), snapshots):
        _try_umount(config)
        subprocess.check_call(
            root_cmd(zfs, "destroy", "-R", snapshot["fullpath"])
        )
        remount(config)


def remove_volume(config):
    zfs = search_env_path("zfs")
    umount = search_env_path("umount")
    for path in _get_possible_snapshot_paths(config):
        try:
            subprocess.check_call(
                root_cmd(zfs, "set", "canmount=noauto", path)
            )
        except subprocess.CalledProcessError:
            click.secho(
                "Failed to execute canmount=noauto, but perhaps not a problem. Trying to continue.",
                fg="yellow",
            )
        try:
            subprocess.check_call(root_cmd(umount, path))
        except subprocess.CalledProcessError:
            pass

        fullpath = (
            translate_poolPath_to_fullPath(Path(path).parent) / Path(path).name
        )
        if "@" in str(fullpath) or _path_exists(fullpath):
            try:
                subprocess.check_call(
                    root_cmd(zfs, "destroy", "-R", path),
                    encoding="utf8",
                    stderr=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                )
            except subprocess.CalledProcessError:
                click.secho(
                    f"Failed to destroy zfs dataset at {path}.", fg="red"
                )
                time.sleep(1)
            click.secho(f"Removed: {path}", fg="yellow")
        else:
            click.secho(f"{path} did not exist and so wasn't removed.")
    clear_all(config)


def translate_poolPath_to_fullPath(zfs_path):
    zfs_path = Path(zfs_path)
    removed = []
    while len(zfs_path.parts) >= 1:
        mountpoint = None
        try:
            mountpoint = subprocess.check_output(
                root_cmd(
                    zfs, "get", "mountpoint", "-H", "-o", "value", zfs_path
                ),
                encoding="utf8",
            ).strip()
        except subprocess.CalledProcessError:
            mountpoint = None
        if mountpoint != "-":
            break
        removed.insert(0, zfs_path.parts[-1])
        zfs_path = Path("/".join(zfs_path.parts[:-1]))
    mountpoint = Path(mountpoint) / "/".join(removed) if mountpoint else None

    return Path(mountpoint) if mountpoint else None


def clear_all(config):
    zfs = search_env_path("zfs")
    zfs_full_path = _get_zfs_path(config)
    _try_umount(config)
    diskpath = translate_poolPath_to_fullPath(zfs_full_path)
    if diskpath and __is_zfs_fs(diskpath):
        subprocess.check_call(root_cmd(zfs, "destroy", "-r", zfs_full_path))
