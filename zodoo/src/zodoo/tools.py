import ipaddress
import urllib.request
from urllib.parse import urlparse
import json
import platform
import passlib
import csv
import inspect
import socket
import uuid
import time
from subprocess import PIPE, STDOUT
import hashlib
import requests
import stat
from contextlib import contextmanager
import re
import inquirer
import inquirer.errors

from pathlib import Path
from typing import Union

try:
    import arrow
except ImportError:
    pass
from pathlib import Path
import tempfile
from datetime import datetime

try:
    from retrying import retry
except ImportError:
    retry = None
from .wait import tcp as tcp_wait
import shutil

try:
    import click
except ImportError:
    pass
import os
import subprocess
import time
import sys

import inspect
from copy import deepcopy
from passlib.context import CryptContext

try:
    import xmlrpclib
except Exception:
    from xmlrpc import client as xmlrpclib


_ROOT_CMD_DOCKER_AVAILABLE = None
_ROOT_CMD_IS_REAL_DOCKER = None
_SUDO_HINT_SHOWN = False


def _sudo_cmd_with_reason(*cmd):
    cmd = [str(part) for part in cmd]
    prompt_cmd = " ".join(cmd).replace("%", "%%")
    return ["sudo", "-p", f"[sudo: {prompt_cmd}] password for %p: ", *cmd]


def _is_real_docker():
    # The privileged-helper trick relies on `--privileged -v /:/host` actually
    # giving us host-root. Podman (also via the docker-shim) does not, so we
    # must not treat a podman binary as a docker substitute.
    global _ROOT_CMD_IS_REAL_DOCKER
    if _ROOT_CMD_IS_REAL_DOCKER is not None:
        return _ROOT_CMD_IS_REAL_DOCKER
    docker = shutil.which("docker")
    if not docker:
        _ROOT_CMD_IS_REAL_DOCKER = False
        return False
    try:
        out = subprocess.run(
            [docker, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        blob = (out.stdout + out.stderr).lower()
    except Exception:
        _ROOT_CMD_IS_REAL_DOCKER = False
        return False
    _ROOT_CMD_IS_REAL_DOCKER = (
        "podman" not in blob and "docker version" in blob
    )
    return _ROOT_CMD_IS_REAL_DOCKER


def _docker_root_helper_base():
    docker = shutil.which("docker")
    if not docker:
        return None
    image = os.environ.get("ZODOO_ROOT_HELPER_IMAGE", "odoo-console:latest")
    return [
        docker,
        "run",
        "--rm",
        "--pull=never",
        "--privileged",
        "--pid=host",
        "--net=host",
        "-v",
        "/:/host",
        "--entrypoint",
        "/usr/sbin/chroot",
        image,
        "/host",
        "/usr/bin/nsenter",
        "--target",
        "1",
        "--mount",
        "--uts",
        "--ipc",
        "--net",
        "--pid",
        "--",
    ]


def _docker_root_helper_available():
    global _ROOT_CMD_DOCKER_AVAILABLE
    if platform.system() != "Linux":
        return False
    if os.environ.get("ZODOO_NO_DOCKER_ROOT") in ("1", "true", "yes"):
        return False
    if _ROOT_CMD_DOCKER_AVAILABLE is None:
        if not _is_real_docker():
            _ROOT_CMD_DOCKER_AVAILABLE = False
        else:
            base = _docker_root_helper_base()
            if not base:
                _ROOT_CMD_DOCKER_AVAILABLE = False
            else:
                result = subprocess.run(
                    base + ["/usr/bin/true"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                _ROOT_CMD_DOCKER_AVAILABLE = result.returncode == 0
    return _ROOT_CMD_DOCKER_AVAILABLE


def _print_sudoers_hint_once():
    global _SUDO_HINT_SHOWN
    if _SUDO_HINT_SHOWN:
        return
    _SUDO_HINT_SHOWN = True
    user = (
        os.environ.get("SUDO_USER")
        or os.environ.get("USER")
        or os.environ.get("LOGNAME")
        or "youruser"
    )
    try:
        click.secho(
            "# Tip: to skip these sudo prompts, drop a file in /etc/sudoers.d/zodoo\n"
            "#   (visudo -f /etc/sudoers.d/zodoo) containing:\n"
            f"#   {user} ALL=(root) NOPASSWD: /usr/sbin/zfs, /sbin/zfs, /usr/bin/umount, /bin/umount, /usr/bin/rsync, /bin/rm",
            fg="bright_black",
            err=True,
        )
    except Exception:
        pass


def root_cmd(*cmd):
    cmd = [str(part) for part in cmd]
    if platform.system() != "Linux":
        return cmd
    # 1) already privileged → just run as-is, no wrapping needed
    if os.geteuid() == 0:
        return cmd
    # 2) real Docker present → privileged host-namespace helper container
    if _docker_root_helper_available():
        return _docker_root_helper_base() + cmd
    # 3) fall back to sudo; show a one-time dim hint about the sudoers entry
    _print_sudoers_hint_once()
    return _sudo_cmd_with_reason(*cmd)


def run_root_cmd(
    cmd,
    *,
    capture=False,
    check=True,
    cwd=None,
    env=None,
    input=None,
    verbose=False,
):
    """Run a command that needs root, escalating in three tiers:

    1. Try the command as-is (works if we already are root, or the operation
       happens to be possible for the current user — e.g. chown on a file
       that's already owned by us).
    2. On Linux with real Docker (not podman) available: run via the
       privileged host-namespace helper container. Avoids password prompts.
    3. Fall back to ``sudo`` with a one-time hint about sudoers config.

    Any non-zero exit (or FileNotFoundError) escalates to the next tier. If
    every tier fails, the last :class:`subprocess.CalledProcessError` is
    re-raised when ``check`` is True. With ``capture=True``, the stdout of the
    successful tier is returned as ``bytes``; otherwise the
    :class:`subprocess.CompletedProcess` is returned.

    Note: ``env`` is applied to the spawned process only. On the Docker tier
    the actual command runs inside a host-namespace helper container, so these
    env vars do NOT reach it — that tier relies on the sudoers ``env_keep``
    whitelist instead. Don't pass ``env`` expecting it to reach a host-root
    command.
    """
    cmd = [str(part) for part in cmd]

    tiers = [("direct", cmd, None)]
    # Already root → no escalation needed (and sudo would fail or loop).
    if os.geteuid() != 0:
        # Tier 2 (privileged Docker helper) is Linux-only — Docker Desktop
        # on macOS/Windows does not give the helper container access to the
        # host root namespace, so it cannot do `chown` on host files.
        if platform.system() == "Linux" and _docker_root_helper_available():
            tiers.append(
                ("docker", _docker_root_helper_base() + cmd, "devnull")
            )
        tiers.append(("sudo", None, "sudo"))

    last_exc = None
    for label, wrapped, stdin_mode in tiers:
        if label == "sudo":
            _print_sudoers_hint_once()
            wrapped = _sudo_cmd_with_reason(*cmd)
        if verbose:
            try:
                click.secho(
                    f"[root_cmd:{label}] {' '.join(wrapped)}",
                    fg="bright_black",
                    err=True,
                )
            except Exception:
                pass
        kw = {"cwd": cwd, "env": env, "check": check}
        if input is not None:
            # input and an explicit stdin are mutually exclusive in
            # subprocess.run; input wins (it manages stdin itself).
            kw["input"] = input
        elif stdin_mode == "devnull":
            kw["stdin"] = subprocess.DEVNULL
        try:
            if capture:
                proc = subprocess.run(wrapped, capture_output=True, **kw)
                return proc.stdout
            return subprocess.run(wrapped, **kw)
        except (subprocess.CalledProcessError, FileNotFoundError) as ex:
            last_exc = ex
            continue
    if last_exc is not None:
        raise last_exc


def get_calling_function_variables():
    # Get the current stack frame
    current_frame = inspect.currentframe()
    # Get the frame of the caller (one level up in the stack)
    caller_frame = current_frame.f_back.f_back
    # Get the local variables of the caller
    caller_locals = caller_frame.f_locals

    for k, v in current_frame.f_back.f_back.f_back.f_locals.items():
        if k not in caller_locals:
            caller_locals[k] = v
    for k, v in current_frame.f_back.f_back.f_back.f_back.f_locals.items():
        if k not in caller_locals:
            caller_locals[k] = v
    for (
        k,
        v,
    ) in current_frame.f_back.f_back.f_back.f_back.f_back.f_locals.items():
        if k not in caller_locals:
            caller_locals[k] = v
    return caller_locals


def odoorpc(config):
    PROXY_PORT = config.PROXY_PORT
    import odoorpc

    if "ODOO_USER" not in os.environ:
        click.secho(
            "Tip: set ODOO_USER and ODOO_PASSWORD in your environment",
            fg="yellow",
        )

    odoo = odoorpc.ODOO("localhost", port=PROXY_PORT)
    username = os.getenv("ODOO_USER", "admin")
    pwd = os.getenv("ODOO_PASSWORD", config.DEFAULT_DEV_PASSWORD or "admin")
    odoo.login(config.DBNAME, username, pwd)
    odoo.config["auto_context"] = False  # often context probided by self
    return odoo


def exe(*params, **kwparams):
    vars = get_calling_function_variables()
    try:
        config = vars["config"]
        PROXY_PORT = config.PROXY_PORT or 8069
        pwd = config.DEFAULT_DEV_PASSWORD or "admin"
    except KeyError:
        PROXY_PORT = 8069
        pwd = "admin"
    host = f"http://localhost:{PROXY_PORT}"
    username = "admin"
    from .odoo_config import get_settings

    config = get_settings()

    def login(username, password):
        socket_obj = xmlrpclib.ServerProxy("%s/xmlrpc/common" % (host))
        return socket_obj.login(config["DBNAME"], username, password)

    uid = login(username, pwd)
    socket_obj = xmlrpclib.ServerProxy("%s/xmlrpc/object" % (host))
    return socket_obj.execute(config["DBNAME"], uid, pwd, *params, **kwparams)


class DBConnection:
    def __init__(self, dbname, host, port, user, pwd):
        assert dbname
        assert host
        assert user
        assert pwd
        self.dbname = dbname
        self.host = host
        self.port = int(port)
        self.user = user
        self.pwd = pwd

    def shortstr(self):
        return f"{self.host}:{self.port}/{self.dbname}"

    def clone(self, dbname=None):
        result = deepcopy(self)
        if dbname:
            result.dbname = dbname
        return result

    def get_psyco_connection(self, db=None):
        """Verbinden und dabei die Zustaende aussitzen, die von allein vergehen.

        Vorher wurde nur "database system is starting up" abgewartet - ein
        herunterfahrendes postgres ("the database system is shutting down",
        etwa waehrend `db reset` den Container neu startet) flog sofort durch.
        Und das `while True` hatte kein Ende: bei einem dauerhaften
        "starting up" haette es fuer immer gewartet.

        Ein neuer Versuch ist hier gefahrlos, es ist noch kein SQL gelaufen.
        """
        import psycopg2

        deadline = time.time() + int(
            os.getenv("PSYCOPG_CONNECT_RETRY_SECONDS", "60")
        )
        while True:
            try:
                return psycopg2.connect(
                    dbname=db or self.dbname,
                    user=self.user,
                    password=self.pwd,
                    host=self.host,
                    port=self.port or None,
                    connect_timeout=int(os.getenv("PSYCOPG_TIMEOUT", "3")),
                )
            except psycopg2.OperationalError as ex:
                if not is_transient_pg_error(ex) or time.time() >= deadline:
                    raise
                time.sleep(2)

    @contextmanager
    def connect(self, db=None):
        conn = self.get_psyco_connection(db=db)
        cr = conn.cursor()
        try:
            yield cr
            conn.commit()
        except Exception:
            conn.rollback()
        finally:
            cr.close()
            conn.close()


def __assert_file_exists(path, isdir=False):
    if not Path(path).exists():
        raise Exception(
            "{} {} not found!".format("Directory" if isdir else "File", path)
        )


def __safe_filename(name):
    name = name or ""
    for c in [":\\/+?*;'\" "]:
        name = name.replace(c, "_")
    return name


def __write_file(path, content):
    with open(path, "w") as f:
        f.write(content)


def __concurrent_safe_write_file(file, content, as_string=True):
    tmpfilename = file.parent / (file.name + ".tmp.safewritefile")
    if tmpfilename.exists():
        tmpfilename.unlink()
    if as_string:
        tmpfilename.write_text(content)
    else:
        tmpfilename.write_bytes(content)
    if file.exists():
        file.unlink()
    shutil.move(tmpfilename, file)


def __append_line(path, line):
    if not Path(path).exists():
        content = ""
    else:
        with open(path) as f:
            content = f.read().strip()
    content += "\n" + line
    with open(path, "w") as f:
        f.write(content)


def __read_file(path, error=True):
    try:
        with open(path) as f:
            return f.read()
    except Exception:
        if not error:
            return ""


def E2(name):
    if name.startswith("$"):
        name = name[1:]
    return os.getenv(name, "")


def __get_odoo_commit():
    from .odoo_config import MANIFEST

    commit = MANIFEST().get("odoo-commit", "")
    if not commit:
        raise Exception("No odoo commit defined.")
    return commit


def table_exists(conn, table):
    exist = _execute_sql(
        conn,
        "select count(*) from information_schema.tables where table_schema='public' and table_name=%s",
        params=(table,),
        fetchone=True,
    )
    if not exist or not exist[0]:
        return False
    return True


# Zustaende, in denen postgres antwortet, aber (noch) nicht bedient. Die
# gehen von allein weg - dafuer lohnt das Warten. Ein "password
# authentication failed" dagegen wird durch Warten nie besser.
_TRANSIENT_PG_ERROR = re.compile(
    r"the database system is (shutting down|starting up|in recovery)"
    r"|the database system is not yet accepting connections"
    r"|could not connect to server"
    r"|connection refused"
    r"|server closed the connection unexpectedly"
    r"|terminating connection due to administrator command"
    r"|no route to host",
    re.IGNORECASE,
)


def is_transient_pg_error(ex):
    return bool(_TRANSIENT_PG_ERROR.search(str(ex)))


def _try_connect(connection):
    """Warten, bis postgres wirklich bedient - aber nur bei Zustaenden, die
    von allein vergehen.

    Vorher stand der @retry auf einer Funktion, die ihre Exception selbst
    abgefangen und nur rot ausgegeben hat. Damit sah retrying nie einen
    Fehler und hat NIE wiederholt: der eine Versuch scheiterte, und der
    eigentliche Aufruf danach lief in denselben Fehler. So ist am 07.09.2026
    der bake-Test gescheitert, weil postgres beim `db reset` gerade
    herunterfuhr ("FATAL: the database system is shutting down").
    """

    @retry(
        retry_on_exception=is_transient_pg_error,
        wait_random_min=500,
        wait_random_max=800,
        stop_max_delay=30000,
    )
    def _probe():
        conn = connection
        if hasattr(conn, "clone"):
            conn = conn.clone(dbname="postgres")
        _execute_sql(conn, "SELECT * FROM pg_catalog.pg_tables;", no_try=True)

    try:
        _probe()
    except Exception as ex:
        # Wie bisher: melden und weitermachen. Ob es wirklich nicht geht,
        # entscheidet der eigentliche Aufruf gleich danach.
        click.secho(str(ex), fg="red")


def _execute_sql(
    connection,
    sql,
    fetchone=False,
    fetchall=False,
    notransaction=False,
    no_try=False,
    params=None,
    return_columns=False,
):
    if not no_try:
        _try_connect(connection)

    def _call_cr(cr):
        cr.execute(sql, params)
        if fetchone:
            return cr.fetchone()
        elif fetchall:
            return cr.fetchall()

    if isinstance(connection, DBConnection):
        conn = connection.get_psyco_connection()
        conn.autocommit = notransaction
        cr = conn.cursor()
        try:
            res = _call_cr(cr)
            conn.commit()
            if return_columns:
                return [x.name for x in cr.description], res
            else:
                return res
        except Exception:
            # If the server dropped the connection during the statement,
            # rollback() raises "connection already closed" and that error
            # would replace the one that explains what went wrong.
            if not conn.closed:
                try:
                    conn.rollback()
                except Exception as rollback_ex:
                    click.secho(
                        f"Rollback failed after SQL error: {rollback_ex}",
                        fg="yellow",
                    )
            raise
        finally:
            for cleanup in (cr.close, conn.close):
                try:
                    cleanup()
                except Exception as cleanup_ex:
                    click.secho(
                        f"Closing the db connection failed: {cleanup_ex}",
                        fg="yellow",
                    )
    else:
        return _call_cr(connection)


def _exists_db(conn, dbname):
    sql = "select count(*) from pg_database where datname=%s"
    conn = conn.clone()
    conn.dbname = "postgres"
    record = _execute_sql(conn, sql, params=(dbname,), fetchone=True)
    if not record or not record[0]:
        return False
    return True


def _exists_table(conn, table_name):
    record = _execute_sql(
        conn,
        (
            "select exists( "
            "   select 1 "
            "   from information_schema.tables "
            "   where table_name = %s "
            ")"
        ),
        params=(table_name,),
        fetchone=True,
    )
    return record[0]


def docker_list_containers(project_name, service_name, status_filter=None):
    cmd = [
        "docker",
        "ps",
        "-a",
        "-q",
        "--no-trunc",
        "--filter",
        f"name=^/{project_name}_{service_name}$",
    ]
    if status_filter:
        cmd += ["--filter", f"status={status_filter}"]
    container_ids = (
        subprocess.check_output(cmd, encoding="utf8").strip().splitlines()
    )
    return container_ids


def _wait_postgres(config, timeout=600):
    started = arrow.get()
    if config.run_postgres:
        conn = config.get_odoo_conn().clone(dbname="postgres")
        container_ids = (
            subprocess.check_output(
                [
                    "docker",
                    "ps",
                    "-a",
                    "-q",
                    "--no-trunc",
                    "--filter",
                    f"name=^/{config.project_name}_postgres$",
                ],
                encoding="utf8",
            )
            .strip()
            .splitlines()
        )

        postgres_containers = []
        any_container = None
        for container_id in container_ids:
            if not container_id:
                continue
            any_container = any_container or container_id
            state = _docker_id_state(container_id)
            if state == "running":
                postgres_containers += [container_id]

        log_container = (
            postgres_containers[0] if postgres_containers else any_container
        )

        deadline = arrow.get().shift(seconds=timeout)
        last_ex = None
        last_log_tail = None
        while True:
            if arrow.get() > deadline:
                # if running containers wait for health state:
                if not postgres_containers:
                    abort(
                        "No running postgres container found. "
                        "Perhaps you have to start it with "
                        "'odoo up -d postgres' first?"
                    )

                raise Exception(
                    f"Timeout waiting postgres reached: {timeout}seconds"
                )
            try:
                _execute_sql(
                    conn.clone(dbname="postgres"),
                    sql=(
                        " SELECT table_schema,table_name "
                        " FROM information_schema.tables "
                        " ORDER BY table_schema,table_name "
                        " LIMIT 1; "
                    ),
                    no_try=True,
                )
                break

            except Exception as ex:
                seconds = (arrow.get() - started).total_seconds()
                if seconds > 10:
                    changed = str(ex) != str(last_ex)
                    if changed:
                        click.secho(
                            f"Waiting again for postgres. Last error is: {str(ex)}",
                            fg="yellow",
                        )
                    last_ex = ex
                    if log_container and (
                        changed
                        or last_log_tail is None
                        or (arrow.get() - last_log_tail).total_seconds() >= 10
                    ):
                        _print_postgres_log_tail(log_container)
                        last_log_tail = arrow.get()
                time.sleep(1)
        click.secho("Postgres now available.", fg="green")


def _print_postgres_log_tail(container_id, lines=10):
    try:
        out = subprocess.run(
            ["docker", "logs", "--tail", str(lines), container_id],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf8",
            errors="replace",
            timeout=5,
        ).stdout
    except Exception as ex:
        click.secho(f"(could not read postgres docker log: {ex})", fg="yellow")
        return
    out = (out or "").strip()
    if not out:
        return
    click.secho(f"--- postgres docker log (tail {lines}) ---", fg="cyan")
    click.echo(out)
    click.secho("--- end postgres docker log ---", fg="cyan")


def _docker_id_state(container_id):
    status = subprocess.check_output(
        [
            "docker",
            "container",
            "ls",
            "--format",
            "{{.State}}",
            "--filter",
            f"id={container_id}",
        ],
        encoding="utf8",
    ).strip()
    return status


def docker_kill_container(container_id, remove=False):
    subprocess.check_call(["docker", "kill", container_id])
    if remove:
        subprocess.check_call(["docker", "rm", container_id])


def _is_container_running(config, machine_name):
    # `docker compose ps -q <svc>` exits non-zero (and prints
    # "no such service: <svc>") when the service isn't declared in the
    # effective compose file — e.g. legacy split-container roles like
    # `cronjobs` / `queuejobs` that have since been merged into the
    # single odoo container. Treat that as "not running" so callers
    # (stop_update_blocking_roles, …) can safely probe legacy names.
    try:
        container_id = __dc_out(config, ["ps", "-q", machine_name]).strip()
    except subprocess.CalledProcessError:
        return False
    if container_id:
        status = _docker_id_state(container_id)
        if status:
            return status == "running"
    return False


def is_up(config, *machine_name):
    assert len(machine_name) == 1
    click.echo(
        (
            "Running"
            if _is_container_running(config, machine_name[0])
            else "Not Running"
        ),
        machine_name[0],
    )


def _isfloat(x):
    try:
        float(x)
    except Exception:
        return False
    else:
        return True


def _makedirs(path):
    path.mkdir(exist_ok=True, parents=True)


def _remove_postgres_connections(connection, dbname, sql_afterwards=""):
    click.echo(f"Removing all current connections from {connection.dbname}")
    if os.getenv("POSTGRES_DONT_DROP_ACTIVITIES", "") == "1":
        click.secho(
            "It was asked to remove database sessions but POSTGRES_DONT_DROP_ACTIVITIES is set to 1 - so i wont do it"
        )
    if _exists_db(connection, dbname):
        SQL = """
            SELECT pg_terminate_backend(pg_stat_activity.pid)
            FROM pg_stat_activity
            WHERE pg_stat_activity.datname = %s
            AND pid <> pg_backend_pid();
            """
        _execute_sql(
            connection.clone(dbname="postgres"),
            SQL,
            params=(dbname,),
            notransaction=True,
        )
        if sql_afterwards:
            _execute_sql(
                connection.clone(dbname="postgres"),
                sql_afterwards,
                notransaction=True,
            )


def __rename_db_drop_target(conn, from_db, to_db):
    from psycopg2 import sql

    if to_db in ("postgres", "template1"):
        raise Exception(f"Invalid: {to_db}")
    _remove_postgres_connections(conn, from_db)
    _remove_postgres_connections(conn, to_db)
    _execute_sql(
        conn.clone(dbname="postgres"),
        sql.SQL("drop database if exists {}").format(sql.Identifier(to_db)),
        notransaction=True,
    )
    _execute_sql(
        conn.clone(dbname="postgres"),
        sql.SQL("alter database {} rename to {}").format(
            sql.Identifier(from_db), sql.Identifier(to_db)
        ),
        notransaction=True,
    )
    _remove_postgres_connections(conn, to_db)


def _merge_env_dict(env):
    res = {}
    for k, v in os.environ.items():
        res[k] = v
    for k, v in env.items():
        res[k] = str(v)
    return res


# BuildKit is on unless the user switched it off, e.g. for podman.
DOCKER_BUILDKIT_DEFAULT = "1"


def _set_default_envs(env):
    env = env or {}
    env.setdefault(
        "DOCKER_BUILDKIT",
        os.getenv("DOCKER_BUILDKIT", DOCKER_BUILDKIT_DEFAULT),
    )
    env["COMPOSE_DOCKER_CLI_BUILD"] = "1"
    # docker compose >= 5 builds missing images through `buildx bake`, also
    # implicitly from `run`/`up` (e.g. cronjobshell during `restore`). Bake
    # then fails with "additional privileges requested: pass
    # --allow=fs.read=..." because the Dockerfiles live in the run dir,
    # outside the build context. `odoo build` already sets this; do it for
    # every compose call so implicit builds do not break.
    env.setdefault("BUILDX_BAKE_ENTITLEMENTS_FS", "0")
    return env


def _compose_process_env():
    """Environment for the `docker compose` process itself.

    The env given to `__dcrun`/`__dcexec` is meant for the container and goes
    in as `-e` flags. Compose also reads variables from its own environment,
    most of all BUILDX_BAKE_ENTITLEMENTS_FS: when `run`/`exec` builds a missing
    image through bake, only the process env decides whether bake fails with
    "additional privileges requested". So pass the defaults here too.
    """
    return _merge_env_dict(_set_default_envs({}))


def __dc(config, cmd, env={}, profile="auto"):
    ensure_project_name(config)
    c = __get_cmd(config, profile=profile) + cmd
    env = _set_default_envs(env)
    # docker compose v2 (>=5.x) silently no-ops `down` when invoked with
    # `-f <abs-path>` from outside that directory — it can't match the
    # already-running containers. Strip the `-f` pair and run with cwd set
    # to the compose-file dir so compose resolves the project from there.
    cwd = None
    if "down" in cmd:
        try:
            idx = c.index("-f")
            compose_path = c[idx + 1]
            cwd = os.path.dirname(compose_path) or None
            c = c[:idx] + c[idx + 2 :]
        except (ValueError, IndexError):
            pass
    return subprocess.check_call(c, env=_merge_env_dict(env), cwd=cwd)


def __dc_out(config, cmd, env={}, profile="auto"):
    ensure_project_name(config)
    c = __get_cmd(config, profile=profile) + cmd
    env = _set_default_envs(env)
    return subprocess.check_output(
        c, env=_merge_env_dict(env), encoding="utf8"
    )


def __dcexec(config, cmd, interactive=True, env=None, user=None):
    ensure_project_name(config)
    env = _set_default_envs(env)
    c = __get_cmd(config)
    c += ["exec"]
    if not interactive:
        c += ["-T"]
    if user:
        c += ["--user", user]
    if env:
        for k, v in env.items():
            c += ["-e", f"{k}={v}"]
    c += cmd
    if interactive:
        subprocess.call(c, env=_compose_process_env())
    else:
        return subprocess.run(c, check=True, env=_compose_process_env())


def __dcrun(
    config,
    cmd,
    interactive=False,
    env={},
    returncode=False,
    pass_stdin=None,
    returnproc=False,
    detached=False,
    name=None,
    write_to_console=None,
):
    ensure_project_name(config)
    env = _set_default_envs(env)
    cmd2 = [os.path.expandvars(x) for x in cmd]
    cmd = ["run"]
    if not interactive:
        cmd += ["-T"]
    if detached:
        cmd += ["-d"]
    if name:
        cmd += ["--name", name]
    cmd += ["--rm"]
    for k, v in env.items():
        cmd += [f"-e{k}={v}"]
    cmd += cmd2
    del cmd2
    cmd = __get_cmd(config) + cmd
    if interactive:
        optional_params = {}
        if pass_stdin:
            optional_params["input"] = pass_stdin
            optional_params["universal_newlines"] = True
            cmd.insert(len(cmd) - 2, "-T")
        else:
            optional_params["stdin"] = sys.stdin
        return subprocess.run(
            cmd, check=True, env=_compose_process_env(), **optional_params
        )
    else:
        if returncode or returnproc:
            process = subprocess.Popen(
                cmd,
                stdout=PIPE,
                stderr=STDOUT,
                close_fds=True,
                env=_compose_process_env(),
            )
            output = ""
            for line in iter(process.stdout.readline, b""):
                line = line.decode("utf-8").strip()
                if write_to_console is True:
                    print(line)
                elif write_to_console:
                    write_to_console(line)
                output += line + "\n"

            process.communicate()
            process.wait()
            if returncode:
                return process.returncode
            return process.returncode, output
        else:
            optional_params = {}
            if pass_stdin:
                optional_params["input"] = pass_stdin
                optional_params["universal_newlines"] = True
            return subprocess.check_output(
                cmd, env=_compose_process_env(), **optional_params
            )


def _askcontinue(config, msg=None):
    if msg:
        click.echo(msg)
    if config and config.force:
        return
    input("Continue? (Ctrl+C to break)")


def _wait_for_port(host, port, timeout=None):
    res = tcp_wait.open(port, host=host, timeout=timeout)
    if not res and timeout:
        raise Exception(f"Timeout elapsed waiting for {host}:{port}")


def __replace_in_file(filepath, text, replacewith):
    with open(filepath) as f:
        content = f.read()
    content = content.replace(text, replacewith)
    with open(filepath, "w") as f:
        f.write(content)


def __rm_file_if_exists(path):
    if path.exists():
        path.unlink()


def __rmtree(config, path):
    path = str(path)
    if not path or path == "/":
        raise Exception(f"Not allowed: {path}")
    if not path.startswith("/"):
        raise Exception(f"Not allowed: {path}")
    if config:
        allowed_prefixes = [
            str(config.dirs["odoo_home"]) + "/tmp",
            str(config.dirs["odoo_home"]) + "/run/",
            # der filestore einer einzelnen datenbank, siehe
            # _cleanup_local_files
            str(config.dirs["odoo_data_dir"]).rstrip("/") + "/filestore/",
        ]
        if not any(path.startswith(x) for x in allowed_prefixes):
            if any(x in path for x in ["/tmp", ".pyenv"]):
                pass
            elif str(path) in map(str, config.dirs.values()):
                pass
            else:
                raise Exception("not allowed")
    if Path(path).exists():
        try:
            shutil.rmtree(path)
        except Exception as ex:
            # could be rights problems:
            UID = os.getuid()
            __try_to_set_owner(UID, path, abort_if_failed=False)
            try:
                shutil.rmtree(path)
            except Exception:
                for file in path.rglob("*"):
                    if not file.is_dir():
                        try:
                            file.unlink()
                        except Exception:
                            click.secho(f"Failed to remove: {file}", fg="red")
                    else:
                        try:
                            shutil.rmtree(file)
                        except Exception:
                            click.secho(f"Failed to remove: {file}", fg="red")


def __safeget(array, index, exception_on_missing, file_options=None):
    if file_options:
        if file_options.exists():
            file_options = "\n" + "\n".join(file_options.glob("*"))
    file_options = file_options or ""
    if len(array) < index + 1:
        raise Exception(exception_on_missing + file_options)
    return array[index]


def get_docker_version():
    try:
        docker = search_env_path("docker")
    except FileNotFoundError:
        return (0, 0, 0)
    version = subprocess.check_output(
        [docker, "--version"], encoding="utf8"
    ).strip()
    # support for stripping debian specific version suffixes
    version = re.sub(r"\+dfsg[0-9]*,", "", version)
    # continue with normal version parsing
    version = list(map(int, version.split(" ")[2].replace(",", "").split(".")))
    return version


def __get_cmd(config, profile="auto"):
    from .consts import _resolve_docker_compose_bin

    if get_docker_version()[0] >= 26:
        cmd = list(config.commands["dc2"])
    else:
        dc_bin = _resolve_docker_compose_bin()
        if not dc_bin:
            abort(
                "Neither 'docker compose' nor 'docker-compose' found in PATH."
            )
        cmd = list(dc_bin) + list(config.commands["dc"])
    if isinstance(profile, str):
        profile = [profile]
    for profile in profile or []:
        if not profile:
            continue
        cmd += ["--profile", profile]
    cmd = [os.path.expandvars(x) for x in cmd]
    return cmd


def __cmd_interactive(config, *params):
    cmd = __get_cmd(config) + list(params)
    if not sys.stdin.isatty():
        # No TTY: strip tty flags and disable TTY allocation explicitly.
        # docker compose run allocates a TTY by default even without -t, so
        # we need -T (--no-TTY) for piped stdin (e.g. odoo shell < script.py).
        # docker exec only needs -i without -t.
        is_run = "run" in cmd
        cmd = [
            x for x in cmd if x not in ["-it", "-t", "--tty", "--interactive"]
        ]
        if is_run:
            # -T disables TTY allocation; compose run keeps stdin open by default
            try:
                run_idx = cmd.index("run")
                cmd.insert(run_idx + 1, "-T")
            except ValueError:
                pass
        else:
            # docker exec: -i keeps stdin open without a TTY
            try:
                exec_idx = cmd.index("exec")
                cmd.insert(exec_idx + 1, "-i")
            except ValueError:
                pass
    res = subprocess.run(cmd)
    if res.returncode:
        click.secho(
            f"Command failed with return code: {res.returncode}:\n{cmd}",
            fg="red",
        )
    return res.returncode

    # ctrl+c leads always to error otherwise
    # if proc.returncode:
    # raise Exception("command failed: {}".format(" ".join(params)))


def __empty_dir(dir, user_out=False):
    dir = Path(dir)
    try:
        for x in dir.glob("*"):
            if x.is_dir():
                if user_out:
                    click.secho(f"Removing {x.absolute()}")
                shutil.rmtree(x.absolute())
            else:
                if user_out:
                    click.secho(f"Removing {x.absolute()}")
                x.unlink()
    except Exception:
        click.secho(f"Could not delete: {dir}", fg="red")
        raise


def __file_default_content(path, default_content):
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(default_content)


def __file_get_lines(path):
    return path.read_text().strip().splitlines()


def _get_machines(config):
    cmd = config.commands["dc"] + ["ps", "--services"]
    out = subprocess.check_output(cmd, cwd=config.dirs["odoo_home"])
    out = set(filter(lambda x: x, out.splitlines()))
    return list(sorted(out))


if retry:

    @retry(wait_random_min=500, wait_random_max=800, stop_max_delay=30000)
    def __get_docker_image():
        """
        Sometimes this command fails; checked with pudb behind call, hostname matches
        container id; seems to be race condition or so
        """
        hostname = os.environ["HOSTNAME"]
        result = [
            x
            for x in subprocess.check_output(
                ["/opt/docker/docker", "inspect", hostname]
            ).splitlines()
            if '"Image"' in x
        ]
        if result:
            result = result[0].split("sha256:")[-1].split('"')[0]
            return result[:12]
        return None


def _file2env(filepath, out_dict=None):
    from . import MyConfigParser

    if not filepath.exists():
        return
    config = MyConfigParser(filepath)
    for k in config.keys():
        if out_dict:
            out_dict[k] = config[k]
        else:
            os.environ[k] = config[k]


def _get_bash_for_machine(machine):
    return "sh"


def __get_installed_modules(config):
    conn = config.get_odoo_conn()
    rows = _execute_sql(
        conn,
        sql=(
            "SELECT name, state from ir_module_module where "
            "state in ('installed', 'to upgrade');"
        ),
        fetchall=True,
    )
    return [x[0] for x in rows]


def __splitcomma(param):
    if isinstance(param, str):
        if not param:
            return []
        return [x.strip() for x in param.split(",") if x.strip()]
    elif isinstance(param, (tuple, list)):
        return list(param)
    raise Exception("not impl")


def __make_file_executable(filepath):
    st = os.stat(filepath)
    os.chmod(filepath, st.st_mode | stat.S_IEXEC)


def is_docker_available():
    try:
        search_env_path("docker")
    except Exception:
        return False
    else:
        return True


def _get_user_primary_group(UID):
    # on osx: UID=501
    id = shutil.which("id")
    return subprocess.check_output(
        [id, "-gn", str(UID)], encoding="utf8"
    ).strip()


def verbose(txt):
    if os.getenv("ZODOO_VERBOSE") == "1":
        click.secho(txt, fg="gray")


def atomic_write_text(path, content, mode=None):
    """Write text content to path atomically via temp file + rename.

    Avoids permission errors when the file was previously created by
    another user (e.g. root inside a Docker container).  The old file
    is replaced in a single rename() call so readers never see a
    partial state.

    mkstemp creates the file with mode 0600. Pass ``mode`` when other
    users must read it; it is set on the temp file before the rename,
    so the file never appears at ``path`` with the wrong mode.
    """
    from pathlib import Path

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.write(fd, content.encode())
        if mode is not None:
            os.fchmod(fd, mode)
    except BaseException:
        os.close(fd)
        os.unlink(tmp)
        raise
    os.close(fd)
    os.replace(tmp, path)


def __try_to_set_owner(UID, path, abort_if_failed=True, verbose=False):
    primary_group = _get_user_primary_group(UID)
    fnd = shutil.which("find")
    find_command = [
        fnd,
        path,
        "-not",
        "-type",
        "l",
        "(",
        "-not",
        "-user",
        str(UID),
        "-o",
        "-not",
        "-group",
        primary_group,
        ")",
    ]
    try:
        res = (
            subprocess.check_output(find_command, encoding="utf8")
            .strip()
            .splitlines()
        )
    except subprocess.CalledProcessError:
        res = []
    res = sorted(list(res))
    if not res:
        return
    for line in filter(bool, res):
        try:
            try:
                if Path(line).exists():
                    run_root_cmd(["chown", str(UID), line])
            except Exception as ex:
                if abort_if_failed:
                    abort(
                        f"Could not set owner {UID} "
                        f"on path {line}; \n\n{ex}"
                    )

            try:
                if Path(line).exists():
                    run_root_cmd(["chgrp", str(primary_group), line])
            except Exception:
                pass

        except FileNotFoundError:
            continue
        else:
            if verbose:
                click.secho(f"Setting ownership {UID} on {line}")


def _display_machine_tips(config, machine_name):
    dir = config.dirs["images"] / machine_name
    if not dir.is_dir():
        return

    for filename in config.dirs["images"].glob("**/tips.txt"):
        filepath = config.dirs["images"] / filename
        if filepath.parent.name == machine_name:
            content = (config.dirs["images"] / filename).read_text()
            click.echo("")
            click.echo("Please note:")
            click.echo("---------------")
            click.echo("")
            click.echo(content)
            click.echo("")
            click.echo("")


def __do_command(cmd, *params, **kwparams):
    cmd = cmd.replace("-", "_")
    return globals()[cmd](*params, **kwparams)


def _get_dump_files(backupdir, fnfilter=None):
    import humanize

    _files = list(backupdir.glob("*"))

    def _get_ctime(filepath):
        if fnfilter and fnfilter not in filepath.name:
            return False
        try:
            return (backupdir / filepath).stat().st_ctime
        except Exception:
            return 0

    rows = []
    for i, file in enumerate(
        sorted(
            filter(lambda x: _get_ctime(x), _files),
            reverse=True,
            key=_get_ctime,
        )
    ):
        filepath = backupdir / file
        delta = arrow.get() - arrow.get(filepath.stat().st_mtime)
        rows.append(
            (
                i + 1,
                file.name,
                humanize.naturaltime(delta),
                humanize.naturalsize(filepath.stat().st_size),
            )
        )

    return rows


def _dropdb(config, conn, dbname):
    if _exists_db(conn, dbname):
        # TODO ask for name
        if not config.force:
            questions = [
                inquirer.Text(
                    "name",
                    message=(
                        f"Database {conn.dbname} will be dropped. "
                        "Please enter the name to delete it "
                        f"({conn.shortstr()})"
                    ),
                )
            ]
            answer = inquirer.prompt(questions)
            if answer["name"] != dbname:
                abort(f"Dropping aborted - you did not answer: {dbname}")
    else:
        click.echo(f"Database does not exist yet: {dbname}")
    click.echo("Stopping all services and creating new database")
    _remove_postgres_connections(conn, dbname, f"drop database {dbname};")

    click.echo(f"Database dropped {dbname}")


def remove_webassets(conn):
    click.echo("Removing web assets")

    from .odoo_config import current_version

    conn = conn.get_psyco_connection()
    cr = conn.cursor()

    queries = []
    if current_version() >= 17.0:
        # Do NOT delete ir_asset here. Since Odoo 15 the bundles are assembled
        # purely from ir.asset records (ir_asset.py::_get_related_assets does a
        # search on them); they are created from the modules' manifest
        # 'assets' key at install/update time and are *not* recreated by a
        # restart or an admin login. Deleting them turns this cache purge into
        # a broken instance until `odoo update` runs - empty bundles, HTTP 500
        # on /web/assets/..., no login. The generated bundle attachments are
        # what has to go, and on 17+ those are addressable by their url.
        queries += [
            "delete from ir_attachment where url like '/web/assets/%';"
        ]
    urls_to_ignore = [
        "/website/static/src/scss/options/user_values.custom.web.assets_common.scss",
        "/website/static/src/scss/options/colors/user_color_palette.custom.web.assets_common.scss",
        "/website/static/src/scss/options/colors/user_theme_color_palette.custom.web.assets_common.scss",
        "/website/static/src/scss/options/colors/user_gray_color_palette.scss",
        "/website/static/src/scss/options/user_values.scss",
        "/web/static/src/scss/asset_styles_company_report.scss",
    ]
    ignore_url_str = ""
    for url in urls_to_ignore:
        ignore_url_str += f" and url != '{url}'"
    # Preserve Odoo 17+ custom SCSS attachments (/_custom/ prefix).
    # These contain user-specific website theme customizations (fonts, colors)
    # set via the website builder and must survive asset cache clears.
    ignore_url_str += " and url not like '/_custom/%'"

    queries += [
        f"delete from ir_attachment where res_model = 'ir.ui.view' and name ilike '%assets_%' {ignore_url_str};",
        f"delete from ir_attachment where res_model = 'ir.ui.view' and name ilike '%web_editor.summernote%' {ignore_url_str};",
        f"delete from ir_attachment where res_model = 'ir.ui.view' and name ilike '%.less%' {ignore_url_str};",
        f"delete from ir_attachment where res_model = 'ir.ui.view' and name ilike '%.scss%' {ignore_url_str};",
        f"delete from ir_attachment where name ilike '/web/%web%asset%' {ignore_url_str}",
        f"delete from ir_attachment where name ilike 'import_bootstrap.less' {ignore_url_str}",
        f"delete from ir_attachment where name ilike '%.less' {ignore_url_str}",
        f"delete from ir_attachment where name ilike '%.scss' {ignore_url_str}",
        f"delete from ir_attachment where name ilike 'web_icon_data' {ignore_url_str}",
        f"delete from ir_attachment where name ilike 'web_editor.summernote.%' {ignore_url_str}",
        f"delete from ir_attachment where name ilike 'web.assets_backend_prod_only.js'",
        # following is like odoo 16:
        f"delete from ir_attachment where name ilike '%.assets_%.css' and res_model = 'ir.ui.view'",
        f"delete from ir_attachment where name ilike '%.assets_%.js' and res_model = 'ir.ui.view'",
    ]
    try:
        with click.progressbar(
            queries, label="Executing queries", length=len(queries)
        ) as bar:
            for query in queries:
                try:
                    bar.update(1, query)
                    cr.execute(query)
                    conn.commit()
                except Exception as ex:
                    click.secho(str(ex), fg="red")
                    continue
    finally:
        cr.close()
        conn.close()
    click.secho(
        "A restart is usually required, when deleting web assets.", fg="green"
    )


def get_dockercompose():
    from . import files
    import yaml

    content = __read_file(files["docker_compose"])
    compose = yaml.safe_load(content)
    return compose


def __running_as_root_or_sudo():
    output = (
        subprocess.check_output(["/usr/bin/id", "-u"]).strip().decode("utf-8")
    )
    return output == "0"


def __replace_all_envs_in_str(content, env):
    """
    Docker does not allow to replace volume names or
    service names, so we do it by hand
    """
    all_params = re.findall(r"\$\{[^\}]*?\}", content)
    for param in all_params:
        name = param
        name = name.replace("${", "")
        name = name.replace("}", "")
        if name in env.keys():
            content = content.replace(param, env[name])
    return content


def __remove_tree(dir, retry=3, interval=2):
    if retry == 0:
        retry = 1
        interval = 0

    E = None
    for i in range(retry):
        try:
            shutil.rmtree(dir)
        except Exception as e:
            E = e
            time.sleep(interval)
        else:
            return
    if E:
        raise E


def _get_crypt_context():
    from .odoo_config import current_version

    if current_version() in [
        9.0,
        10.0,
        11.0,
        12.0,
        13.0,
        14.0,
        15.0,
        16.0,
    ]:
        return CryptContext(schemes=["pbkdf2_sha512", "md5_crypt"])
    elif current_version() in [17.0, 18.0, 19.0, 20.0]:
        MIN_ROUNDS = 600_000
        return CryptContext(
            schemes=["pbkdf2_sha512", "plaintext"],
            deprecated=["auto"],
            pbkdf2_sha512__rounds=max(MIN_ROUNDS, 0),
        )
    else:
        raise NotImplementedError(current_version())


def __hash_odoo_password(pwd):
    return _get_crypt_context().encrypt(pwd)


def __verify_password(pwd, hash):
    try:
        valid, replacement = _get_crypt_context().verify_and_update(pwd, hash)
    except passlib.exc.UnknownHashError:
        return False
    return valid


def abort(msg, nr=1):
    click.secho(msg, fg="red", bold=True)
    sys.exit(nr)


def rsync_progress_param():
    test = subprocess.check_output(["rsync", "--version"], encoding="utf8")
    version = test.splitlines()[0]
    match = re.search(r"\brsync\s+version\s+(\d+)\.(\d+)\.(\d+)\b", version)
    version = tuple(map(int, match.groups()))
    if (os.getenv("CI") or "").lower() in ["true", "1"]:
        return None
    if version >= (3, 2, 0):
        return "--info=progress2"
    else:
        return "--progress"


@retry(wait_random_min=1000, wait_random_max=5000, stop_max_attempt_number=5)
def sync_folder(dir, dest_dir, excludes=None):
    import platform

    click.secho(f"Syncing folders {dir} -> {dest_dir}", fg="yellow")
    dir = Path(dir)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(exist_ok=True, parents=True)
    if not dir or not dest_dir or len(str(dir)) < 5 or len(str(dest_dir)) < 5:
        raise Exception(f"invalid dirs: {dir} {dest_dir}")

    if platform.system() in ["Linux", "Darwin"]:
        # No progress output here on purpose: sync_folder runs on every
        # `odoo reload` for source trees and just spams the logs. The big
        # snapshot volume copies keep their progress (lib_db_snapshots_*).
        cmd = [
            "rsync",
            str(dir) + "/",
            str(dest_dir) + "/",
            "-r",
            "-l",
            "--delete-after",
        ]
        for exclude in list(excludes or []) + ["__pycache__", "*.pyc"]:
            cmd += [f"--exclude={exclude}"]
        subprocess.check_call(cmd)
    else:
        raise NotImplementedError()


@retry(wait_random_min=1000, wait_random_max=5000, stop_max_attempt_number=5)
def rsync(src, dest, options="-ar", exclude=None):
    exclude = exclude or ""
    exclude_option = []
    for x in exclude:
        exclude_option += ["--exclude", x]
    if not isinstance(options, list):
        options = [options]
    subprocess.check_call(
        ["rsync", str(src) + "/", str(dest) + "/"] + options + exclude_option
    )


def copy_dir_contents(dir, dest_dir, exclude=None):
    assert dir.is_dir()
    assert dest_dir.is_dir()
    exclude = exclude or []
    rsync(dir, dest_dir, options=["-ar"], exclude=exclude)
    __try_to_set_owner(whoami(), dest_dir, abort_if_failed=False)


def _get_host_ip():
    conn = os.getenv("SSH_CONNECTION", "")
    if conn:
        conn = [x for x in conn.split(" ") if x]
        return conn[2]


def __assure_gitignore(gitignore_file, content):
    p = Path(gitignore_file)
    if not p.exists():
        p.write_text(content + "\n")
        return
    content = str(content).strip()
    filecontent = gitignore_file.read_text().strip() + "\n"
    exists = [l for l in filecontent.splitlines() if l.strip() == content]
    if not exists:
        with p.open("a") as f:
            f.write("\n" + content + "\n")


def __needs_docker(config):
    if not config.use_docker:
        click.secho("Docker needed USE_DOCKER=1", fg="red")
        sys.exit(1)


def exec_file_in_path(filename):
    def _g():
        for p in [
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
        ]:
            filepath = Path(p) / filename
            if filepath.exists():
                yield filepath

    try:
        return next(_g())
    except StopIteration:
        inpath = shutil.which(filename)
        if inpath:
            return inpath
        raise FileNotFoundError(f"Could not find in path: {filename}")


def measure_time(method):
    def wrapper(*args, **kwargs):
        started = datetime.now()
        result = method(*args, **kwargs)
        ended = datetime.now()
        duration = (ended - started).total_seconds()
        if os.getenv("ZODOO_VERBOSE", "") == "1":
            click.secho(
                (f"Took: {duration} seconds for {method}"), fg="yellow"
            )
        return result

    return wrapper


def _extract_python_libname(x):
    if "@" in x:
        # return vcs refs
        return x
    regex = re.compile(r"[\w\-\_\.]*")
    x = x.replace("-", "_")
    match = re.findall(regex, x)[0]
    return match


def split_hub_url(config):
    """
    Splits hub url into user, password and url and prefix
    user:password@registry.itewimmer.de:443/prefix
    """
    url = config.HUB_URL
    if not url:
        click.secho(
            (
                "No docker registry hub configured."
                "Please set setting HUB_URL in settings file."
            ),
            fg="yellow",
        )
        return None
    if "@" in url:
        username, password = url.split(":", 1)
        password = password.split("@")[0]
        url = url.split("@")[1]
    else:
        username, password = "", ""
    url, prefix = url.split("/", 1)
    return {
        "url": url,
        "password": password,
        "username": username,
        "prefix": prefix,
    }


def execute_script(config, script, message):
    if script.exists():
        click.secho(f"Executing reload script: {script}", fg="green")
        subprocess.run([str(script)], check=False)
    else:
        if config.verbose:
            click.secho(f"{message}\n{script}", fg="yellow")


def get_services(config, based_on, yml=None):
    import yaml

    content = yml or yaml.safe_load(config.files["docker_compose"].read_text())

    def collect():
        for service_name, service in content["services"].items():
            merge = service.get("labels", {}).get("compose.merge")
            if merge and based_on in merge or merge == based_on:
                yield service_name

    res = list(set(collect()))
    return res


def search_env_path(executable_file):
    def _search():
        for path in os.getenv("PATH").split(":"):
            yield from Path(path).glob(executable_file)

    res = list(_search())
    if res:
        return res[0]
    raise FileNotFoundError(f"Not found: {executable_file}")


def download_file_and_move(url, dest):
    file = download_file(url)
    file.rename(dest)


def download_file(url):
    print(f"Downloading {url}")
    local_filename = url.split("/")[-1]
    with requests.get(url, stream=True) as r:
        with open(local_filename, "wb") as f:
            shutil.copyfileobj(r.raw, f)

    return Path(local_filename)


def get_hash(text):
    if isinstance(text, str):
        text = text.encode("utf8")
    return hashlib.sha1(text).hexdigest()


def remove_pycs(path):
    path = path.absolute()
    if not path.is_dir():
        return
    for cachedir in bashfind(path, name="__pycache__", type="d"):
        shutil.rmtree(cachedir)
    for file in bashfind(path, name="*.pyc", type="f"):
        file.unlink()


def get_directory_hash(path):
    click.secho(f"Calculating hash for {path}", fg="yellow")
    # "-N required because absolute path is used"
    remove_pycs(path)
    try:
        hex = (
            subprocess.check_output(
                ["dtreetrawl", "-N", "--hash", "-R", path], encoding="utf8"
            )
            .strip()
            .split(" ")[0]
            .strip()
        )
    except Exception as ex:
        if onM1():
            return ""
        raise
    return hex


def onM1():
    return platform.machine() == "aarch64"


def git_diff_files(path, commit1, commit2):
    params = [
        "git",
        "diff",
        "--name-only",
    ]
    if commit1:
        params += [commit1]
    if commit2:
        params += [commit2]
    output = subprocess.check_output(
        params,
        encoding="utf8",
        cwd=path,
    )
    filepaths = list(filter(bool, output.splitlines()))
    return filepaths


def _binary_zip(folder, destpath):
    assert not destpath.exists()
    if not Path(folder).exists():
        raise Exception(f"Could not zip folder: {folder}")
    subprocess.run(
        [
            "sh",
            "-c",
            'cd "$1" && tar c . | pv | pigz > "$2"',
            "--",
            str(folder),
            str(destpath),
        ],
        check=True,
    )
    if not destpath.exists():
        raise Exception(f"file {destpath} not generated")


def try_ignore_exceptions(execute, exceptions, timeout=10):
    started = arrow.get()
    while True:
        try:
            execute()
        except exceptions:
            if (arrow.get() - started).total_seconds() > timeout:
                raise
            else:
                time.sleep(0.5)
        except Exception:
            raise
        else:
            break


@contextmanager
def autocleanpaper(filepath=None, strict=False):
    if strict:
        assert filepath
    else:
        filepath = Path(filepath or tempfile._get_default_tempdir()) / next(
            tempfile._get_candidate_names()
        )

    try:
        yield filepath
    finally:
        if filepath.exists():
            if filepath.is_dir():
                shutil.rmtree(filepath)
            else:
                filepath.unlink()


def put_appendix_into_file(appendix, input_filepath, output_filepath):
    output_filepath = Path(output_filepath)
    content = f"{appendix}" + Path(input_filepath).read_text()
    output_filepath.write_text(content)


def _get_version():
    import inspect
    import os
    from pathlib import Path

    current_dir = Path(
        os.path.dirname(
            os.path.abspath(inspect.getfile(inspect.currentframe()))
        )
    )
    version = (current_dir / "version.txt").read_text().strip()
    return version


def get_filesystem_of_folder(path):
    df = search_env_path("df")
    lines = (
        subprocess.check_output([df, "-T", path], encoding="utf8")
        .strip()
        .splitlines()
    )
    fstype = list(filter(bool, lines[1].replace("\t", " ").split(" ")))[1]
    return fstype


def get_git_hash(path=None):
    return subprocess.check_output(
        ["git", "log", "-n", "1", "--format=%H"],
        cwd=path or os.getcwd(),
        encoding="utf8",
    ).strip()


def is_git_clean(path=None, ignore_files=None):
    ignore_files = ignore_files or []
    path = path or Path(os.getcwd())
    if not (path / ".git").exists():
        return True
    status = (
        subprocess.check_output(
            ["git", "status", "--porcelain"], encoding="utf8", cwd=path
        )
        .strip()
        .splitlines()
    )
    status = list(
        filter(
            lambda x: x.strip().split(" ", 1)[1] not in ignore_files, status
        )
    )
    if status:
        click.secho(f"unclean git: {status}")
    return not status


def fix_sudo_user_rights(path):
    if not os.getenv("SUDO_USER"):
        return
    subprocess.check_call(
        [
            "find",
            path,
            "-not",
            "-user",
            os.getenv("SUDO_USER"),
            "-exec",
            "chown",
            os.getenv("SUDO_USER"),
            "{}",
            ";",
        ]
    )


def _sudo_vars_apply():
    """Whether $SUDO_USER/$SUDO_UID describe who we should act as.

    They do when sudo took us *to root*: then the effective user says nothing
    and the invoking human is the one we mean. They do not with
    `sudo -u <other>` - there the effective user is exactly who we should be,
    while SUDO_USER still names whoever called sudo.

    Believing them unconditionally is how `sudo -iu odoo` out of a root shell
    produced OWNER_UID=0 (SUDO_USER=root): the odoo container then tried
    `usermod -u 30000 root` on PID 1 and died at startup.
    """
    return os.getuid() == 0


def whoami(id=False):
    if _sudo_vars_apply() and os.getenv("SUDO_USER") and id:
        return int(
            subprocess.check_output(
                ["/usr/bin/id", "-u", os.environ["SUDO_USER"]], encoding="utf8"
            ).strip()
        )
    elif _sudo_vars_apply() and os.getenv("SUDO_USER") and not id:
        return os.getenv("SUDO_USER")
    elif _sudo_vars_apply() and os.getenv("SUDO_UID") and id:
        return int(os.getenv("SUDO_UID"))
    elif _sudo_vars_apply() and os.getenv("SUDO_UID") and not id:
        return subprocess.check_output(
            ["/usr/bin/id", "-u", "-n", os.environ["SUDO_UID"]],
            encoding="utf8",
        ).strip()
    elif id:
        whoami = subprocess.check_output(
            ["/usr/bin/id", "-u"], encoding="utf8"
        ).strip()
        return int(whoami)
    whoami = subprocess.check_output(
        ["/usr/bin/whoami"], encoding="utf8"
    ).strip()
    return whoami


@contextmanager
def download_file(url):
    local_filename = url.split("/")[-1]
    with tempfile.TemporaryDirectory(suffix=".download") as tmpdir:
        file = Path(tmpdir) / local_filename
        with requests.get(url, stream=True) as r:
            r.raise_for_status()
            with open(file, "wb") as f:
                for chunk in r.iter_content(chunk_size=8192):
                    # If you have chunk encoded response uncomment if
                    # and set chunk_size parameter to None.
                    # if chunk:
                    f.write(chunk)
        yield file


def _sanitize_project_name(name, max_len=50):
    """Shorten a project name to max_len characters.

    Docker's embedded DNS server rejects labels longer than 63 chars.
    Container names are <project>_<service>, so we cap the project name at 50
    to leave room for any service suffix.

    Strategy:
      1. Lowercase the name. Docker Compose rejects project names containing
         uppercase letters, so ticket-style directories like
         ``ZO-05216-foo`` must be folded to lowercase.
      2. Only if that is still too long: strip underscores, which pad length
         without adding information. Doing this unconditionally renamed every
         project whose directory contains underscores - a directory
         ``cicd_3dm_odoo_staging17`` resolved to ``cicd3dmodoostaging17``,
         which has no ``~/.odoo/run/<project>/settings``. Commands invoked
         without ``-p`` then silently ran against an unconfigured project
         (``config.ODOO_FILES`` is None, so e.g. `filestore unshare` aborts
         with "No filestore at None") while `-p <dirname>` worked. Underscores
         are valid in Docker Compose project names, so there is no reason to
         drop them while the name still fits.
      3. If still too long, cut from the centre so both the prefix (which
         encodes the product/repo) and the suffix (which often carries the
         ticket number or branch tag) are preserved.
    """
    name = name.lower()
    if len(name) > max_len:
        name = name.replace("_", "")
    if len(name) > max_len:
        half = max_len // 2
        name = name[:half] + name[-(max_len - half) :]
    return name


def _project_name_from_settings(restrict):
    """Return PROJECT_NAME if it is explicitly defined in a settings file.

    A name found here was set on purpose (the user decoupled project-name
    from the source directory), so callers can treat it like an explicit
    -p override and skip the directory-name sanity check.
    """

    def _get_project_name_from_file(path):
        path = Path(path)
        if not path.exists():
            return
        pj = [x for x in path.read_text().split("\n") if "PROJECT_NAME" in x]
        if pj:
            return pj[0].split("=")[-1].strip()

    if restrict:
        paths = restrict
    else:
        paths = [Path(os.path.expanduser("~/.odoo/settings"))]

    for path in paths:
        pj = _get_project_name_from_file(path)
        if pj:
            return pj
    return None


def _get_default_project_name(restrict):
    from .exceptions import NoProjectNameException

    if os.environ.get("project_name") and _is_in_container():
        return os.environ.get("project_name", None)

    pj = _project_name_from_settings(restrict)
    if pj:
        return pj

    customs_root = _get_customs_root(Path(os.getcwd()))
    if customs_root:
        root = Path(customs_root)
        if (root / "MANIFEST").exists():
            name = root.name
            for c in " ?:/*\\!@#$%^&*().":
                name = name.replace(c, "_")
            name = _sanitize_project_name(name)
            return name
    raise NoProjectNameException(
        "No default project name could be determined."
    )


def _search_path(filename):
    filename = Path(filename)
    filename = filename.name
    paths = os.getenv("PATH", "").split(":")

    # add probable pyenv path also:
    execparent = Path(sys.executable).parent
    if execparent.name in ["bin", "sbin"]:
        paths = [execparent] + paths

    for path in paths:
        path = Path(path)
        if (path / filename).exists():
            return str(path / filename)


def _get_customs_root(p):
    # arg_dir = p
    if p:
        while len(p.parts) > 1:
            if (p / "MANIFEST").exists():
                return p
            p = p.parent


def _shell_complete_file(ctx, param, incomplete):
    incomplete = os.path.expanduser(incomplete)
    if not incomplete:
        start = Path(os.getcwd())
    else:
        start = Path(incomplete).parent
    parts = list(filter(bool, incomplete.split("/")))
    if Path(incomplete).exists() and Path(incomplete).is_dir():
        start = Path(incomplete)
        filtered = "*"
    else:
        filtered = "*"
        if parts:
            filtered = parts[-1] + "*"
    files = list(start.glob(filtered))
    return sorted(map(str, files))


def _shell_complete_machines(ctx, param, incomplete):
    project_name = _get_default_project_name(None)
    dc = _get_default_docker_compose_file()
    if not project_name or not dc.exists():
        return []
    cmd = [
        "docker",
        "compose",
        "-f",
        str(dc),
        "ps",
    ]
    machines = (
        subprocess.check_output(cmd, encoding="utf8").strip().splitlines()
    )
    machines = list(map(lambda x: x.split(" ")[0], machines))
    machines = list(map(lambda x: x[len(project_name) + 1 :], machines))
    # Add legacy supervisor-redirect names so users get tab-completion for
    # `odoo restart odoo_web` etc., including hyphen and dot variants.
    # _LEGACY_ROLE_MAP lives in lib_control_with_docker — import lazily to
    # avoid a heavy module import at completion time.
    try:
        from .lib_control_with_docker import _LEGACY_ROLE_MAP

        legacy_underscored = list(_LEGACY_ROLE_MAP.keys())
        legacy = (
            legacy_underscored
            + [n.replace("_", "-") for n in legacy_underscored]
            + [n.replace("_", ".") for n in legacy_underscored]
        )
        machines = list(dict.fromkeys(machines + legacy))
    except Exception:
        pass
    if incomplete:
        machines = list(filter(lambda x: incomplete in x, machines))
    return machines


def _get_default_docker_compose_file():
    project_name = _get_default_project_name(None)
    f = Path(
        os.path.expanduser(f"~/.odoo/run/{project_name}/docker-compose.yml")
    )
    return f


def _shell_complete_services(ctx, param, incomplete):
    f = _get_default_docker_compose_file()
    if not f.exists():
        return []
    content = _parse_yaml(__read_file(f))
    services = content.get("services", {}).keys()

    if incomplete:
        services = list(
            filter(
                lambda x: x.lower().startswith(incomplete.lower()), services
            )
        )
    return list(map(str, services))


def ensure_project_name(config):
    if not config.project_name:
        abort("Project name missing.")


def _get_filestore_folder(config):
    return config.dirs["odoo_data_dir"] / "filestore" / config.dbname


def _write_file(file, content):
    s = ""
    if file.exists():
        s = file.read_text()
    if s != content:
        file.write_text(content)
        return True
    return False


def _make_sure_module_is_installed(
    ctx, config, modulename, repo_url, update=False
):
    from .module_tools import DBModules
    from .module_tools import Module
    from .odoo_config import MANIFEST
    from .odoo_config import current_version
    from .module_tools import NotInAddonsPath
    from .cli import Commands
    from gimera.gimera import add as gimera_add
    from gimera.gimera import apply as gimera_apply

    dest_path = Path("addons_zodoo") / modulename

    manifest = MANIFEST()
    try:
        Module.get_by_name(modulename)
    except (KeyError, NotInAddonsPath):
        path = dest_path
        if not path.exists():
            ctx.invoke(
                gimera_add,
                url=repo_url,
                path=str(path),
                branch=str(current_version()),
                type="integrated",
            )
            ctx.invoke(
                gimera_apply,
                repos=[str(path)],
                no_auto_commit=True,
                non_interactive=True,
                no_patches=True,
            )

            # if not yet there, then pack into "addons_framework"
            addons_paths = manifest.get("addons_paths", [])

            if str(path) not in addons_paths:
                addons_paths += [str(path)]
                manifest["addons_paths"] = addons_paths
    if update:
        ctx.invoke(
            gimera_apply,
            repos=[str(dest_path)],
            update=True,
            no_auto_commit=True,
            non_interactive=True,
            no_patches=True,
        )
    install = manifest.get("install", [])
    if modulename not in install:
        install += [modulename]
    manifest["install"] = install

    addons_path = str(dest_path)
    addons_paths = manifest["addons_paths"]
    if addons_path not in addons_paths:
        addons_paths.append(addons_path)
    manifest["addons_paths"] = addons_paths

    manifest.rewrite()
    state = DBModules.get_meta_data(modulename)
    if state and state["state"] == "installed":
        return

    Commands.invoke(
        ctx,
        "update",
        module=[modulename],
        no_restart=False,
        no_dangling_check=True,
        no_update_module_list=False,
        non_interactive=True,
    )


def bashfind(path, name=None, wholename=None, type=None, maxdepth=None):
    # -L follows symbolic links during traversal (needed for ~/.odoo/images/
    # which may contain symlinked subdirectories on CI runners).
    cmd = ["find", "-L", path]
    if type:
        cmd += ["-type", type]
    if maxdepth:
        cmd += ["-maxdepth", str(maxdepth)]
    if wholename:
        cmd += ["-wholename", wholename]
    if name:
        cmd += ["-name", name]
    if not Path(path).exists():
        return []
    files = subprocess.check_output(cmd, encoding="utf8").splitlines()
    return list(map(lambda x: Path(path) / x, files))


def _update_setting(conn, key, value):
    value = str(value)
    row = _execute_sql(
        conn,
        "SELECT value FROM ir_config_parameter WHERE key = %s",
        params=(key,),
        fetchone=True,
    )
    if not row:
        _execute_sql(
            conn,
            "INSERT INTO ir_config_parameter(key, value, create_date, write_date) values(%s, %s, now(), now());",
            params=(key, value),
        )
    else:
        _execute_sql(
            conn,
            "UPDATE ir_config_parameter SET value = %s where key = %s",
            params=(value, key),
        )


def _get_setting(conn, key):
    rec = _execute_sql(
        conn,
        "SELECT value FROM ir_config_parameter WHERE key = %s",
        params=(key,),
        fetchone=True,
    )
    if rec:
        return rec[0]


@contextmanager
def cwd(path):
    remember = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(remember)


@contextmanager
def atomic_write(file):
    tempfile = file.parent / f"{file.name}.{uuid.uuid4()}"
    try:
        yield tempfile

        os.replace(tempfile, file)

    except Exception:
        if tempfile.exists():
            try:
                tempfile.unlink()
            except Exception:
                pass
        raise


def pretty_xml(xmlstring):
    with autocleanpaper() as tempfile:
        tempfile.write_bytes(xmlstring)
        formatted = subprocess.check_output(
            ["xmllint", "--format", tempfile],
            env={
                "XMLLINT_INDENT": "    ",
            },
        )
        return formatted


def __get_postgres_volume_name(config):
    if config.NAMED_ODOO_POSTGRES_VOLUME:
        return config.NAMED_ODOO_POSTGRES_VOLUME
    return f"{config.project_name}_odoo_postgres_volume"


def get_volume_fullpath(name):
    return get_docker_volumes() / name


def get_docker_volumes():
    DOCKER_VOLUMES = Path("/var/lib/docker/volumes")
    return DOCKER_VOLUMES


def get_directory_size(path):
    size = subprocess.check_output(["du", "-s", path], encoding="utf8")
    size = size.splitlines()[-1].split()[0]
    return int(size)


def _get_xml_id(config, model, id):
    conn = config.get_odoo_conn()
    rows = _execute_sql(
        conn,
        "select module, name from ir_model_data where res_id=%s and model=%s",
        params=(id, model),
        fetchall=True,
    )
    if rows:
        return f"{rows[0][0]}.{rows[0][1]}"


def print_prod_env(config):
    if config.devmode:
        return
    click.secho("!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!", fg="magenta")
    click.secho("        PRODUCTION ENVIRONMENT      ", fg="magenta")
    click.secho("!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!", fg="magenta")
    time.sleep(2)


def force_input_hostname():
    hostname = socket.gethostname()
    value = click.prompt(
        f"Please type the hostname of the machine again [{hostname}]"
    )
    if value != hostname:
        abort(f"You typed {value} but {hostname} was expected.")


def start_postgres_if_local(ctx, config):
    from .cli import Commands

    if config.run_postgres:
        Commands.invoke(ctx, "up", machines=["postgres"], daemon=True)
        Commands.invoke(ctx, "wait_for_container_postgres", missing_ok=True)


def update_setting(config, name, value, null=None, setting_file=None):
    from .myconfigparser import MyConfigParser

    configparser = MyConfigParser(
        setting_file or config.files["project_settings"]
    )
    if null:
        configparser.pop(name)
    else:
        configparser[name] = value
    configparser.write()


def update_docker_service(config, service_name, service_content):
    import yaml

    filepath = config.files["project_docker_compose.home.project"]
    click.secho(f"Writing to {filepath}", fg="yellow")
    content = __read_file(filepath)
    compose = yaml.safe_load(content)
    compose["services"][service_name] = service_content
    content = yaml.dump(compose, default_flow_style=False)
    __write_file(filepath, content)


def _parse_yaml(content):
    import yaml

    return yaml.safe_load(content)


def _is_db_initialized(cr):
    return _exists_table(cr, "ir_module_module")


def _output_clipboard_csv(rows):
    fieldnames = rows[0].keys()
    writer = csv.DictWriter(sys.stdout, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(rows)


def _get_available_robottests(ctx, param, incomplete):
    from .robo_helpers import _get_all_robottest_files
    from .odoo_config import customs_dir

    path = customs_dir() or Path(os.getcwd())
    path = path / (Path(os.getcwd()).relative_to(path))
    testfiles = list(map(str, _get_all_robottest_files(path))) or []
    if incomplete:
        if "/" in incomplete:
            testfiles = list(
                filter(lambda x: str(x).startswith(incomplete), testfiles)
            )
        else:
            testfiles = list(filter(lambda x: incomplete in x, testfiles))
    return sorted(testfiles)


def _get_available_unittests(ctx, param, incomplete):
    from .odoo_config import MANIFEST, customs_dir
    from .module_tools import Module

    try:
        root = customs_dir()
        if not root:
            return []
        manifest = MANIFEST()
        if not manifest:
            return []
        modules = manifest.get("install", [])
        results = []
        for module_name in modules:
            try:
                module = Module.get_by_name(module_name)
            except Exception:
                continue
            for f in module.path.glob("tests/test*.py"):
                try:
                    results.append(str(f.relative_to(root)))
                except ValueError:
                    results.append(str(f))
            results.append(module_name)
        if incomplete:
            if "/" in incomplete:
                results = [x for x in results if x.startswith(incomplete)]
            else:
                results = [x for x in results if incomplete in x]
        return sorted(results)
    except Exception:
        return []


def _get_available_modules(ctx, param, incomplete):
    from .odoo_config import MANIFEST, customs_dir

    try:
        manifest = MANIFEST()
        if not manifest:
            raise Exception("no manifest")
    except Exception:
        return []
    modules = set()
    root = customs_dir()
    if root:
        for addons_path in manifest.get("addons_paths", []):
            p = root / addons_path
            if not p.is_dir():
                continue
            for child in p.iterdir():
                if child.is_dir() and (child / "__manifest__.py").exists():
                    modules.add(child.name)
    if not modules:
        modules = set(manifest.get("install", []))
    if incomplete:
        modules = [x for x in modules if incomplete in x]
    return sorted(modules)


def validation_error(reason):
    """Reject an inquirer answer with a reason.

    inquirer treats ANY truthy return from a `validate` callable as "this is
    fine". The tempting one-liner

        validate=lambda _, x: x.isdigit() or "Must be a number"

    therefore ACCEPTS every wrong answer: on failure it returns the error
    text, which is truthy. Raising is the only way to reject, and it is what
    shows the reason to the user.
    """
    raise inquirer.errors.ValidationError("", reason=reason)


def validate_nonempty(_, value):
    """Use directly as `validate=validate_nonempty`."""
    if not str(value).strip():
        validation_error("Required")
    return True


def validate_port(_, value):
    """Use directly as `validate=validate_port`."""
    value = str(value).strip()
    if not (value.isdigit() and 1 <= int(value) <= 65535):
        validation_error("Must be a port between 1 and 65535")
    return True


def is_interactive():
    v = os.getenv("ZODOO_INTERACTIVE", "1")
    return v == "1"


def create_network(name="aptcache-net"):
    # Check if the network already exists
    result = subprocess.run(
        [
            "docker",
            "network",
            "ls",
            "--filter",
            f"name=^{name}$",
            "--format",
            "{{.Name}}",
        ],
        capture_output=True,
        text=True,
    )

    if name in result.stdout.splitlines():
        click.secho(f"Network '{name}' already exists.", fg="green")
        return

    # Create the network
    click.secho(f"Creating Docker network '{name}'...", fg="yellow")
    try:
        subprocess.run(["docker", "network", "create", name], check=True)
        click.secho(f"Network '{name}' created successfully.", fg="green")
    except subprocess.CalledProcessError as e:
        abort(str(e))


def remove_comments(content):
    content = [
        line.strip()
        for line in content
        if line.strip() and not line.startswith("#")
    ]
    return content


def remove_comments_not_snippets(content):
    content = [
        line.strip()
        for line in content
        if line.strip()
        and (
            not line.startswith("#")
            or line.startswith("#___SNIPPET")
            or line.startswith("#!")
        )
    ]
    return content


def copy_into_docker(strcontent, container_name, dest_path):
    with autocleanpaper() as tfile:
        tfile.write_text(strcontent)

        subprocess.run(
            [
                "docker",
                "cp",
                tfile,
                f"{container_name}:{dest_path}",
            ],
            check=True,
        )


def docker_get_file_content(container_name, file_path):
    res = subprocess.run(
        [
            "docker",
            "exec",
            container_name,
            "cat",
            str(file_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    content = res.stdout.strip()
    content = content.splitlines()
    return content


def get_local_ips():
    import netifaces

    ips = []
    for iface in netifaces.interfaces():
        addrs = netifaces.ifaddresses(iface).get(netifaces.AF_INET, [])
        for addr in addrs:
            ip = addr.get("addr")
            if ip and not ip.startswith("127."):
                ips.append(ip)
    return ips


def choose_ip(ips):
    import inquirer

    choices = ips + ["Enter manually..."]
    questions = [
        inquirer.List(
            "ip",
            message="Choose an IP address",
            choices=choices,
        )
    ]
    answers = inquirer.prompt(questions)
    if answers["ip"] == "Enter manually...":
        manual = inquirer.text(message="Enter IP address:")
        return manual
    return answers["ip"]


def get_arch():
    return platform.uname().machine  # aarch64


def _yamldump(content):
    import yaml

    class NoAliasDumper(yaml.SafeDumper):
        def ignore_aliases(self, data):
            return True

    file_content = yaml.dump(
        content, default_flow_style=False, sort_keys=False
    )  # , Dumper=NoAliasDumper)
    return file_content


def get_latest_python_patch_version(version_prefix: str) -> str:
    """
    Fetches the latest Python patch version for a given major.minor version (e.g. '3.12').

    Args:
        version_prefix (str): The major.minor version (e.g. '3.12')

    Returns:
        str: The latest full version string (e.g. '3.12.3')
    """
    base_url = "https://www.python.org/ftp/python/"
    html = urllib.request.urlopen(base_url).read().decode()
    all_versions = re.findall(r'href="(\d+\.\d+\.\d+)/"', html)

    matching_versions = [
        v for v in all_versions if v.startswith(version_prefix + ".")
    ]

    if not matching_versions:
        raise ValueError(
            f"No matching versions found for prefix '{version_prefix}'"
        )

    latest = sorted(
        matching_versions, key=lambda s: list(map(int, s.split(".")))
    )[-1]
    return latest


def has_unpushed_commits(repo: str = ".") -> bool:
    """
    Return True if *repo* contains commits that have not yet been pushed
    to its configured upstream branch.

    • Raises RuntimeError if the current branch has no upstream
      or *repo* is not a Git working tree.
    • Compatible with Python 3.7+ (uses standard subprocess & Path only).
    """
    repo_path = Path(repo).resolve()

    # 1) Determine the upstream (fails if there is none)
    upstream = subprocess.run(
        [
            "git",
            "-C",
            str(repo_path),
            "rev-parse",
            "--abbrev-ref",
            "--symbolic-full-name",
            "@{u}",
        ],
        text=True,
        capture_output=True,
    )
    if upstream.returncode != 0:
        raise RuntimeError("Current branch has no upstream (git push -u …?)")

    # 2) Count commits in HEAD that are not in the upstream
    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo_path),
            "rev-list",
            "--count",
            "--left-only",
            "@{u}...HEAD",
        ],
        text=True,
        capture_output=True,
        check=True,
    )
    return int(result.stdout.strip()) > 0


def odoorpc(config):
    import odoorpc as odoorpc_module
    import getpass

    odoo = odoorpc_module.ODOO("localhost", port=int(config.PROXY_PORT))
    for password in [None, "1", "admin"]:
        try:
            odoo.login(
                config.DBNAME, "admin", password or config.DEFAULT_DEV_PASSWORD
            )
        except:
            pass
        else:
            break
    else:
        click.secho("Login failed - perhaps try password.")
        password = getpass.getpass("Password: ")
        odoo.login(config.DBNAME, "admin", password)

    return odoo


def am_i_inside_docker_container():
    from pathlib import Path
    import platform

    if platform.system() == "Darwin":
        return False
    # Linux: might be host or container
    try:
        c = Path("/proc/1/cgroup").read_text()
        if any(x in c for x in ("docker", "kubepods", "containerd", "podman")):
            return True
            return "Container (cgroup marker)"
    except FileNotFoundError:
        pass
    return False


def on_osx() -> bool:
    return platform.system() == "Darwin"


def on_windows_wsl() -> bool:
    if not Path("/proc/version").exists():
        return False
    return (
        "WSL_DISTRO_NAME" in os.environ
        or "microsoft" in open("/proc/version").read().lower()
    )


def get_best_python(desired_version):
    try:
        subprocess.run(["pyenv", "prefix", desired_version], check=True)
    except subprocess.CalledProcessError:
        subprocess.run(
            ["pyenv", "install", desired_version], text=True, check=True
        )

    subprocess.run(["pyenv", "local", desired_version], check=True)
    pythonexec = subprocess.run(
        ["pyenv", "which", "python"],
        text=True,
        check=True,
        capture_output=True,
    ).stdout.strip()
    return pythonexec


def require_homebrew():
    if platform.system() != "Darwin":
        return  # Homebrew is macOS-only, silently ignore elsewhere

    if not shutil.which("brew"):
        raise RuntimeError(
            "Homebrew is not installed.\n"
            "Install it from https://brew.sh and re-run this command."
        )


def vscode_setting(key, value):
    from .odoo_config import customs_dir

    path = customs_dir() or Path(os.getcwd())
    vscode = path / ".vscode" / "settings.json"
    vscode.parent.mkdir(parents=True, exist_ok=True)
    content = "{}"
    if vscode.exists():
        content = vscode.read_text()
    content = json.loads(content)
    content[key] = value
    vscode.write_text(json.dumps(content, indent=4))


def load_json(content):
    try:
        return json.loads(content)
    except Exception:
        click.secho(content, fg="red")
        raise


def fast_file_hash(
    path: Union[str, Path], algo: str = "blake2b", chunk_size: int = 8192
) -> str:
    """
    Compute a fast cryptographic hash of a file by streaming it in chunks.

    Defaults to BLAKE2b, which is fast and secure, and available in Python stdlib.
    For even faster (non-cryptographic) hashing, you'd need a third-party lib (e.g., xxhash).

    Args:
        path: File path.
        algo: Hash algorithm name supported by hashlib (e.g., "blake2b", "sha256", "md5").
        chunk_size: Read size in bytes per iteration.

    Returns:
        Hex digest string.
    """
    p = Path(path)
    h = hashlib.new(algo)

    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            h.update(chunk)

    return h.hexdigest()


def _has_container_marker():
    """True when docker or podman left its marker file.

    podman creates /run/.containerenv instead of /.dockerenv.
    """
    return any(Path(x).exists() for x in ("/.dockerenv", "/run/.containerenv"))


def _is_in_container():
    if _has_container_marker():
        return True
    # Kubernetes (e.g. EKS with containerd and cgroup v2) creates no
    # /.dockerenv and /proc/1/cgroup only shows "0::/", so neither check
    # below matches. Every pod gets KUBERNETES_SERVICE_HOST injected.
    if os.environ.get("KUBERNETES_SERVICE_HOST"):
        return True
    try:
        cgroup = Path("/proc/1/cgroup").read_text()
        return (
            "docker" in cgroup
            or "containerd" in cgroup
            or "kubepods" in cgroup
        )
    except Exception:
        return False


def split_external_domains(value):
    """Split an EXTERNAL_DOMAIN value into a list of domains.

    EXTERNAL_DOMAIN may contain multiple domains separated by commas.
    """
    if not value:
        return []
    return [d.strip() for d in value.split(",") if d.strip()]


def public_base_url(domain, port):
    """Join domain and port — omit ":port" when domain is a public hostname.

    Hostnames are typically fronted by a reverse proxy on 80/443, so the
    internal port would produce an unreachable URL. Empty domains, localhost,
    and IP addresses still get the port (no proxy in front).

    When ``domain`` is a comma-separated list, only the first entry is used.
    """
    domains = split_external_domains(domain) if isinstance(domain, str) else []
    if domains:
        domain = domains[0]
    if not domain:
        return f":{port}"
    host = urlparse(domain).hostname or domain.split(":", 1)[0].strip("/")
    if host in ("localhost", "127.0.0.1"):
        return f"{domain}:{port}"
    try:
        ipaddress.ip_address(host)
        return f"{domain}:{port}"
    except ValueError:
        return domain


def public_base_urls(domain, port):
    """Return all public base URLs for a (possibly comma-separated) EXTERNAL_DOMAIN."""
    domains = (
        split_external_domains(domain)
        if isinstance(domain, str)
        else list(domain or [])
    )
    if not domains:
        return [public_base_url("", port)]
    return [public_base_url(d, port) for d in domains]


def _owner_name(uid):
    try:
        import pwd

        return pwd.getpwuid(uid).pw_name
    except (ImportError, KeyError):
        return str(uid)


def warn_if_foreign_owner(path):
    """Warn when the project tree belongs to a different user than us.

    The classic case is a root shell inside /home/odoo/odoo. Every file the
    command touches from there ends up owned by root, and the odoo user can
    no longer write it. The damage surfaces much later and looks unrelated:
    a build that stops with "permission denied", a git checkout that fails,
    a container that will not start because its settings file is not
    readable. By then nobody remembers the one command that was run as the
    wrong user.

    Related: OWNER_UID=0 (see settings._check_owner_uid), which is the same
    mistake reaching the container. That one is fatal and therefore aborts;
    this one is merely very likely wrong, so it warns.

    Returns the message it printed, or None. Never raises - a failing
    ownership check must not stop a command from running.
    """
    if not hasattr(os, "getuid"):  # non-posix
        return None
    try:
        if _is_in_container():
            # The entrypoint deliberately rewrites uids in there, so a
            # mismatch is the normal state and says nothing.
            return None
        path = Path(path)
        owner_uid = os.stat(path).st_uid
        my_uid = os.getuid()
    except (OSError, ValueError, TypeError):
        return None

    if owner_uid == my_uid:
        return None

    owner = _owner_name(owner_uid)
    me = _owner_name(my_uid)
    msg = f"{path} belongs to '{owner}' but you are running as '{me}'."
    if my_uid == 0:
        msg += (
            f"\nEverything this command writes will end up owned by root, "
            f"and '{owner}' will not be able to change it afterwards. "
            f"Use `su - {owner}` (not `sudo -iu {owner}`, which leaves "
            "SUDO_USER=root behind and produces OWNER_UID=0)."
        )
    else:
        msg += (
            f"\nFiles written now may not be readable for '{owner}'. "
            "Check whether you are in the right account."
        )
    click.secho(f"\nWARNING: {msg}\n", fg="red", bold=True)
    return msg
