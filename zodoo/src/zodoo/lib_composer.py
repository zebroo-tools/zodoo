# Part of Zebroo GmbH. See LICENSE file for full copyright and licensing details (www.zebroo.de/license).
import traceback
import re
import socket

import threading
from .tools import bashfind
import json
import arrow
import threading
import time
import collections
import grp
import base64
import platform
from pathlib import Path
import importlib.util
from copy import deepcopy
import subprocess
import importlib
import sys
import shutil
import os
import tempfile
import copy
import click
from . import module_tools
from . import tools
from .tools import __assure_gitignore
from .tools import get_latest_python_patch_version
from .tools import update_setting
from .tools import __replace_all_envs_in_str
from .tools import __running_as_root_or_sudo
from .tools import _makedirs
from .tools import __try_to_set_owner
from .tools import whoami
from .tools import abort
from .tools import __read_file
from .tools import get_docker_version
from .tools import _parse_yaml
from .tools import get_hash
from .cli import cli, pass_config, Commands
from .lib_clickhelpers import AliasedGroup
from .odoo_config import MANIFEST
from .tools import execute_script
from .tools import DOCKER_BUILDKIT_DEFAULT
from .tools import _has_container_marker
from .tools import ensure_project_name
from .tools import update_docker_service
from .tools import autocleanpaper
from .tools import sync_folder
from .tools import _yamldump
from .tools import _shell_complete_services
from .tools import on_osx, on_windows_wsl
from .tools import load_json
from .tools import remove_comments_not_snippets
from .tools import __rmtree

import inspect
import os
from pathlib import Path

current_dir = Path(
    os.path.dirname(os.path.abspath(inspect.getfile(inspect.currentframe())))
)


@cli.group(cls=AliasedGroup)
@pass_config
def composer(config):
    pass


@composer.command(
    help="Show the effective docker-compose config (merged from all sources)."
)
@click.option(
    "-f", "--full", is_flag=True, help="Otherwise environment is shortened."
)
@click.argument(
    "service-name", required=False, shell_complete=_shell_complete_services
)
@pass_config
@click.pass_context
def config(ctx, config, service_name, full=True):
    import yaml

    content = yaml.safe_load(config.files["docker_compose"].read_text())

    def minimize(d):
        if isinstance(d, dict):
            for k in list(d.keys()):
                if k in ["environment"]:
                    d.pop(k)
                    continue
                minimize(d[k])

        if isinstance(d, list):
            for item in d:
                minimize(item)

    if not full:
        minimize(content)

    if service_name:
        content = {service_name: content["services"][service_name]}

    content = _yamldump(content)
    process = subprocess.Popen(["/usr/bin/less"], stdin=subprocess.PIPE)
    process.stdin.write(content.encode("utf-8"))
    process.communicate()


def _get_arch():
    mapping = {
        "x86_64": "amd64",
        "aarch64": "arm64",
    }
    arch = subprocess.check_output(["uname", "-m"], encoding="UTF-8").strip()
    if arch in mapping:
        return mapping[arch]
    else:
        return arch


_RELOAD_LOCK_TIMEOUT = 300  # 5 minutes


# Project-delta block: the only volatile-ARG section of the rendered
# project Dockerfile. Inserted into common.docker at the
# `MARKER PROJECT_DELTA_INSERT` slot — that's AFTER the static zodoo-CLI
# install and BEFORE the destructive cleanup that wipes /var/lib/dpkg.
# This ordering means a new project pip dep only invalidates these few
# layers (+ the inherently volatile cleanup/tar steps that depend on
# venv content), not the ~25 layers of static common-docker setup.
_PROJECT_DELTA_BLOCK = """\
# ----------------------------------------------------------------------
# PROJECT DELTA — volatile-ARG section. Adding a new project pip / deb
# dep changes ODOO_PROJECT_REQUIREMENTS / ODOO_PROJECT_DEB_REQUIREMENTS
# and invalidates these layers, but nothing above. Framework
# requirements are passed as a *constraints* file only so transitive
# deps cannot silently upgrade Odoo-pinned packages.
# ----------------------------------------------------------------------
ARG ODOO_PROJECT_REQUIREMENTS
ARG ODOO_PROJECT_DEB_REQUIREMENTS
ARG ODOO_FRAMEWORK_REQUIREMENTS
ARG CUSTOMS_SHA

COPY bin/check_sha.sh /usr/local/bin
RUN /bin/bash /usr/local/bin/check_sha.sh "$CUSTOMS_SHA"

# Project-specific Debian packages. apt-get update needed because the
# base image may have pruned its apt cache.
RUN echo "$ODOO_PROJECT_DEB_REQUIREMENTS" | base64 --decode > /root/project_deb_requirements.txt
RUN touch /opt/container_settings && . /opt/container_settings && apt-get $(cat /etc/apt_options) update
RUN xargs /etc/apt_install < /root/project_deb_requirements.txt

# Project-specific pip packages (delta over Odoo's requirements.txt,
# which was already installed in the base image's venv).
RUN echo "$ODOO_PROJECT_REQUIREMENTS" | base64 --decode > /root/project_requirements.txt
RUN echo "$ODOO_FRAMEWORK_REQUIREMENTS" | base64 --decode > /root/framework_constraints.txt
RUN if [ -s /root/project_requirements.txt ]; then \\
        pip3 install $(cat /etc/pip_options) -c /root/framework_constraints.txt -r /root/project_requirements.txt; \\
    else \\
        echo "No project-specific pip requirements to install."; \\
    fi
"""


def _acquire_reload_lock(lock_file):
    """Acquire a file-based lock. Stale locks older than 5 minutes are removed."""
    lock_file = Path(lock_file)
    while True:
        if lock_file.exists():
            try:
                age = time.time() - lock_file.stat().st_mtime
            except FileNotFoundError:
                continue
            if age > _RELOAD_LOCK_TIMEOUT:
                click.secho(
                    f"Removing stale reload lock (age: {int(age)}s)",
                    fg="yellow",
                )
                try:
                    lock_file.unlink()
                except FileNotFoundError:
                    pass
            else:
                click.secho(
                    f"Waiting for reload lock (age: {int(age)}s) ...",
                    fg="yellow",
                )
                time.sleep(3)
                continue
        try:
            fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return
        except FileExistsError:
            continue


def _release_reload_lock(lock_file):
    """Release the reload lock."""
    try:
        Path(lock_file).unlink()
    except FileNotFoundError:
        pass


@composer.command(
    name="reload", help="Switches to project in current working directory."
)
@click.option("--demo", is_flag=True, help="Enabled demo data.")
@click.option("-d", "--db", required=False)
@click.option("-p", "--proxy-port", required=False)
@click.option("-m", "--mailclient-gui-port", required=False, default=None)
@click.option("--headless", is_flag=True, help="Dont start a web-server")
@click.option("--devmode", is_flag=True)
@click.option(
    "-c",
    "--additional_config",
    help="Base64 encoded configuration like in settings",
)
@click.option(
    "-cR",
    "--additional_config_raw",
    help="like ODOO_DEMO=1;RUN_PROXY=0; you can pass internally a 'dict' here, which is converted",
)
@click.option("--no-gimera-apply", is_flag=True)
@click.option(
    "--docker-compose",
    help="additional docker-compose files, separated by colon :",
)
@click.option("-s", "--include-src", help="include source")
@pass_config
@click.pass_context
def do_reload(
    ctx,
    config,
    db,
    demo,
    proxy_port,
    mailclient_gui_port,
    headless,
    devmode,
    additional_config,
    additional_config_raw,
    docker_compose,
    no_gimera_apply,
    include_src,
):
    from .myconfigparser import MyConfigParser
    from .module_tools import NotInAddonsPath

    if headless and proxy_port:
        click.secho(
            ("Proxy Port and headless together not compatible."), fg="red"
        )
        sys.exit(-1)

    config.TARGETARCH = _get_arch()

    # Check DEVMODE from project settings directly (the combined
    # settings file may not exist yet or gets deleted during reload)
    from .myconfigparser import MyConfigParser as _MCP

    _devmode = False
    for _sf in ["project_settings", "user_settings", "system_settings"]:
        _path = config.files.get(_sf)
        if _path and _path.exists():
            _val = _MCP(_path).get("DEVMODE", "")
            if _val == "1":
                _devmode = True
                break

    if _devmode:
        from .lib_setup import next_port

        ctx.invoke(next_port)

    click.secho(
        f"Current Project Name: {config.project_name}", bold=True, fg="green"
    )

    # Global lock to prevent concurrent reloads on the same machine
    lock_file = Path(os.environ["HOME"]) / ".odoo" / ".reload.lock"
    _acquire_reload_lock(lock_file)

    SETTINGS_FILE = config.files.get("settings")
    if SETTINGS_FILE and SETTINGS_FILE.exists():
        SETTINGS_FILE.unlink()

    additional_config_file = None
    try:
        if additional_config:
            additional_config_text = base64.b64decode(additional_config)
            with tempfile.NamedTemporaryFile(suffix=".", delete=False) as _f:
                additional_config_file = Path(_f.name)
                _f.write(additional_config_text)
            additional_config = MyConfigParser(additional_config_file)
            click.secho(
                f"Additional config provided in {additional_config_file}:"
            )
            for line in additional_config_text.decode("utf-8").split("\n"):
                click.secho("\t" + line)

        if additional_config_raw:
            additional_config_raw = "\n".join(additional_config_raw.split(";"))
            additional_config = additional_config or ""
            additional_config += "\n" + additional_config_raw

        additional_config = (
            "\n".join(
                filter(
                    lambda x: not x.startswith("#"),
                    map(
                        lambda x: x.strip(),
                        (additional_config or "").splitlines(),
                    ),
                )
            )
        ) + "\n"
        if additional_config:
            # conflicts with demo flag
            if "ODOO_DEMO=1\n" in additional_config:
                demo = True

        if docker_compose:
            docker_compose = docker_compose.split(":")

        if include_src:
            additional_config += "\nSRC_EXTRA=0"

        try:
            internal_reload(
                ctx=ctx,
                config=config,
                db=db,
                demo=demo,
                devmode=devmode,
                headless=headless,
                proxy_port=proxy_port,
                mailclient_gui_port=mailclient_gui_port,
                additional_config=additional_config,
                additional_docker_configuration_files=docker_compose,
                no_gimera_apply=no_gimera_apply,
            )
        except NotInAddonsPath as ex:
            abort(str(ex))

    finally:
        if additional_config_file and additional_config_file.exists():
            additional_config_file.unlink()
        _release_reload_lock(lock_file)

    setup_launch_json(config)
    _setup_claude_settings(config)
    _install_zebroo_extension()
    final_notes(config)


def internal_reload(
    ctx,
    config,
    db,
    demo,
    devmode,
    headless,
    proxy_port,
    mailclient_gui_port,
    additional_config=None,
    additional_docker_configuration_files=None,
    no_gimera_apply=False,
):
    threading.current_thread().config = config
    ensure_project_name(config)
    additional_docker_configuration_files = (
        additional_docker_configuration_files or []
    )
    defaults = {
        "config": config,
        "db": db,
        "demo": demo,
        "HOST_CUSTOMS_DIR": config.WORKING_DIR,
        "QUEUEJOB_CHANNELS_FILE": config.files["queuejob_channels_file"],
    }
    from .myconfigparser import MyConfigParser

    if devmode:
        defaults["DEVMODE"] = 1
    if demo:
        defaults["ODOO_DEMO"] = 1
    if headless:
        defaults.update(
            {
                "RUN_PROXY": 1,
                "RUN_PROXY_PUBLISHED": 0,
                "RUN_ROUNDCUBE": 1,
                "RUN_MAIL": 1,
                "RUN_CUPS": 0,
            }
        )
    if proxy_port:
        defaults["PROXY_PORT"] = proxy_port
    if mailclient_gui_port:
        defaults["ROUNDCUBE_PORT"] = mailclient_gui_port

    if additional_config:
        with autocleanpaper() as paper:
            paper.write_text(additional_config)
            addconfig = MyConfigParser(paper)
            for key in addconfig.keys():
                defaults[key] = addconfig[key]
            del addconfig

        if defaults:
            if config.verbose:
                click.secho(f"Additional config: {defaults}")

    ODOO_VERSION = str(MANIFEST()["version"]).split(".")[0]
    KEY_ODOO_VERSION = f"RUN_ODOO_VERSION_{ODOO_VERSION}"
    os.environ[KEY_ODOO_VERSION] = ODOO_VERSION
    defaults[KEY_ODOO_VERSION] = ODOO_VERSION

    before_reload(config)

    # assuming we are in the odoo directory
    _do_compose(
        **defaults,
        additional_docker_configuration_files=additional_docker_configuration_files,
        no_gimera_apply=no_gimera_apply,
        ctx=ctx,
        ODOO_VERSION=ODOO_VERSION,
    )

    _execute_after_reload(config)

    # update a possible robot file also
    Commands.invoke(ctx, "robot:make-var-file")

    _check_python_version_supported(config.ODOO_PYTHON_VERSION, ODOO_VERSION)


def _read_odoo_python_range(release_file):
    """Read MIN_PY_VERSION and MAX_PY_VERSION from Odoo's release.py.

    Returns ((min_major, min_minor), (max_major, max_minor)); an entry is
    None when the constant is missing (older Odoo versions do not define
    them). Returns None when the file does not exist.
    """
    release_file = Path(release_file)
    if not release_file.exists():
        return None
    content = release_file.read_text(errors="replace")

    def _get(name):
        match = re.search(
            rf"^{name}\s*=\s*\(\s*(\d+)\s*,\s*(\d+)", content, re.M
        )
        return (int(match.group(1)), int(match.group(2))) if match else None

    return _get("MIN_PY_VERSION"), _get("MAX_PY_VERSION")


def _odoo_release_file():
    from .odoo_config import customs_dir

    return customs_dir() / MANIFEST().odoo_dir / "odoo" / "release.py"


def _check_python_version_supported(
    python_version, odoo_version, release_file=None
):
    """Abort when the Odoo source does not support the chosen Python version.

    The supported range comes from MIN_PY_VERSION/MAX_PY_VERSION in the
    project's odoo/release.py, so zodoo keeps no own table. Odoo itself only
    warns above MAX_PY_VERSION; zodoo aborts, because the requirements and
    C extensions of that Odoo version are not tested with newer Pythons.
    """
    from .lib_base_image import python_minor

    chosen = python_minor(python_version)
    if not chosen:
        return
    shown = ".".join(map(str, chosen))
    hint = (
        "Choose a supported version, e.g. "
        "'odoo setting ODOO_PYTHON_VERSION=3.12.11', then run 'odoo reload'."
    )

    if release_file is None:
        release_file = _odoo_release_file()
    py_range = _read_odoo_python_range(release_file)
    if py_range is None and float(odoo_version) >= 19.0:
        # Odoo 19+ always ships the range; a missing file means the Odoo
        # source is not checked out (yet), so only the minimum is checked.
        click.secho(
            f"Could not read the Python range of Odoo {odoo_version}: "
            f"{release_file} not found. Only the minimum Python 3.10 is "
            "checked; run 'odoo reload' again once the Odoo source is there.",
            fg="yellow",
        )
    min_py, max_py = py_range or (None, None)

    if not min_py and float(odoo_version) >= 17.0:
        # Fallback for checkouts without the constants in release.py.
        min_py = (3, 10)

    if min_py and chosen < min_py:
        abort(
            f"Python {shown} is too old for Odoo {odoo_version}: "
            f"needs at least {'.'.join(map(str, min_py))}. {hint}"
        )
    if max_py and chosen > max_py:
        abort(
            f"Python {shown} is not supported by Odoo {odoo_version}: "
            f"the Odoo source ({release_file}) allows "
            f"{'.'.join(map(str, min_py or (3, 0)))} to "
            f"{'.'.join(map(str, max_py))}. {hint} "
            "Or update the Odoo source if a newer release supports it."
        )


def _tweak_config(ODOO_VERSION, config):
    from .myconfigparser import MyConfigParser

    settings = MyConfigParser(config.files["settings"])
    PIP_OPTIONS_BASE = (
        "--no-cache-dir --no-build-isolation --retries 20 --timeout 120 "
    )
    PIP_OPTION_NO_BUILDISOL = "--no-cache-dir --no-build-isolation "
    # Use the local pip proxy as an `--extra-index-url` rather than the
    # primary `--index-url`: pip still queries it (so cached packages
    # come straight from the proxy when available) but pypi.org remains
    # the default index. pip alone would still retry a dead extra index
    # 20 times per package; common_snippets/apt_proxy drops it from
    # /etc/pip_options when the cache does not answer during the build.
    # NOTE: with --extra-index-url pip picks the highest version across BOTH
    # indexes. This is only safe when the proxy is a pull-through pypi cache
    # (identical versions). If it ever hosts private packages with higher
    # version numbers, that is a dependency-confusion vector.
    PIP_OPTION_INDEX_URL = (
        f" --extra-index-url http://{config.PIP_PROXY_IP}/index "
        f"--trusted-host {config.PIP_PROXY_IP} "
    )
    if settings.get("PIP_PROXY_IP") == "ignore" or not settings.get(
        "PIP_PROXY_IP"
    ):
        settings["PIP_OPTIONS"] = PIP_OPTIONS_BASE + PIP_OPTION_NO_BUILDISOL
        settings["PIP_OPTIONS_NO_BUILDISOLATION"] = PIP_OPTIONS_BASE
    else:
        settings["PIP_OPTIONS"] = (
            PIP_OPTIONS_BASE + PIP_OPTION_NO_BUILDISOL + PIP_OPTION_INDEX_URL
        )
        settings["PIP_OPTIONS_NO_BUILDISOLATION"] = (
            PIP_OPTIONS_BASE + PIP_OPTION_INDEX_URL
        )

    m = MANIFEST()
    if not settings.get("ODOO_PYTHON_VERSION"):
        if m.get("python_version", None):
            settings["ODOO_PYTHON_VERSION"] = m["python_version"]

    if not settings.get("ODOO_PYTHON_VERSION"):
        _find_suitable_python_version(ODOO_VERSION, settings)

    settings.write()


def _find_suitable_python_version(ODOO_VERSION, settings):
    ODOO_VERSION = int(ODOO_VERSION)
    if settings.get("ODOO_PYTHON_VERSION"):
        return

    def _get():
        if ODOO_VERSION == 16:
            return "3.11.10"
        elif ODOO_VERSION == 17:
            return "3.12.11"
        elif ODOO_VERSION in [18, 19, 20]:
            return "3.12.11"
        elif ODOO_VERSION == 15:
            return "3.9.17"
        elif ODOO_VERSION in [12, 13]:
            # Beide Abbilder wenden `patches/python_3.8.email.patch` an, die
            # 3.8er Reihe ist hier also gesetzt; 3.8.20 ist deren letzte.
            return "3.8.20"
        elif ODOO_VERSION == 11:
            # Bewusst offen: Odoo 11 baut auf buster und wird nirgends mehr
            # neu gebaut. Wer es doch tut, soll die Fassung selbst waehlen,
            # statt hier einen ungeprueften Wert zu erben.
            return None
        else:
            raise NotImplementedError(ODOO_VERSION)

    version = _get()
    if not version:
        # Vorher landete None in den Einstellungen und der Fehler kam erst
        # beim Schreiben als "None value not allowed for: ODOO_PYTHON_VERSION"
        # - eine Meldung, die nicht sagt, was zu tun ist.
        abort(
            f"Fuer Odoo {ODOO_VERSION} ist keine Python-Fassung hinterlegt. "
            "Bitte selbst waehlen: odoo setting ODOO_PYTHON_VERSION=3.x.y"
        )
    settings["ODOO_PYTHON_VERSION"] = version


def _execute_after_reload(config):
    execute_script(
        config,
        config.files["after_reload_script"],
        "You may provide a custom after reload script here:",
    )


def _set_defaults(config, defaults):
    defaults["HOST_RUN_DIR"] = config.HOST_RUN_DIR
    defaults["NETWORK_NAME"] = config.project_name
    defaults["project_name"] = config.project_name
    m = MANIFEST()
    defaults["ODOO_VERSION_INT"] = int(float(m["version"]))
    defaults.setdefault("ZODOO_REGISTRY_URL", "registry.zebroo.de")
    # No default username/password: admin/zebroo has not been a valid account
    # on registry.zebroo.de for a long time (the registry answers 401). As a
    # default it only did harm — it made every host look as if it had
    # credentials, so `odoo build` ran a `docker login` that could not
    # succeed, and the settings suggested a login that was never possible.
    # Credentials are per user and only needed for pushing; `odoo build`
    # asks for them once a push is due and writes them to ~/.odoo/settings
    # (see lib_zodoo_registry._get_push_credentials). Pulling the prebuilt
    # CPython image is anonymous, which is why the URL default above is
    # enough to make a fresh machine fast.


def _do_compose(
    config,
    db="",
    demo=False,
    additional_docker_configuration_files=None,
    no_gimera_apply=False,
    include_src=False,
    ctx=None,
    ODOO_VERSION=None,
    **forced_values,
):
    """
    builds docker compose, proxy settings, setups odoo instances
    """
    from .settings import _export_settings

    # rows = []
    # headers = ["Name", "Value"]
    # rows.append(("project-name", config.project_name))
    # rows.append(("cwd", os.getcwd()))
    # rows.append(("whoami", whoami()))
    # rows.append(("run-dir", config.dirs["run"]))
    # rows.append(("cmd", " ".join(sys.argv)))
    # if config.restrict:
    #     for file in config.restrict:
    #         rows.append(("restrict to", file))
    #         del file

    # click.secho(tabulate(rows, headers, tablefmt="fancy_grid"), fg="yellow")

    defaults = {}
    _set_defaults(config, defaults)
    setup_settings_file(
        ctx, config, db, demo, ODOO_VERSION=ODOO_VERSION, **defaults
    )
    _export_settings(config, forced_values)

    _prepare_filesystem(config)
    _tweak_config(ODOO_VERSION, config)
    _execute_after_settings(config)

    yamlcompose = _prepare_yml_files_from_template_files(
        config, additional_docker_configuration_files
    )
    _merge_odoo_dockerfile(config, yamlcompose)
    _copy_all_dockerfiles_to_run_dir_and_set_dockerfile_in_dockercompose(
        config, yamlcompose
    )

    _fix_dockercompose_config(config, yamlcompose)

    _redo_if_settings_missing(ctx, config)

    _copy_zodoo_src(ctx, config)

    _dump_yamlcompose(config, yamlcompose)

    _export_container_buildsettings(ctx, config, yamlcompose)

    click.secho(
        f"Built the docker-compose file: {config.files['docker_compose']}",
        fg="green",
    )


def _abort_if_rewriting_from_foreign_container(config, yamlcompose):
    """Refuse to rewrite docker-compose.yml with container-internal paths.

    The bind mount sources in the compose file are resolved by the docker
    daemon on the HOST. When zodoo runs inside a container whose home differs
    from the host's, it writes the paths it sees in there - e.g. the robot
    image's user has ``/opt/robot`` as home, so every source turns into
    ``/opt/robot/.odoo/...``, which does not exist on the host. The containers
    then start with empty mounts, i.e. without their code, and die with
    ``ModuleNotFoundError: No module named 'zodoo'`` - while the visible
    symptom is only that the instance never answers again.

    Detection compares the home prefix of the *existing* file against ours;
    that is what makes a mismatch provable instead of guessed. Nothing to
    compare (no file yet) means nothing to protect against.
    """
    # Only docker and podman containers: a Kubernetes pod or a plain cgroup hit
    # does not talk to a docker daemon whose bind mounts could break.
    if not _has_container_marker():
        return
    if os.getenv("ZODOO_ALLOW_CONTAINER_RECONFIG") == "1":
        return

    dest_file = config.files["docker_compose"]
    if not dest_file.exists():
        return

    marker = "/.odoo/"
    current_home = str(Path.home())
    foreign = set()
    for match in re.finditer(
        r"source: (\S+)" + re.escape(marker), dest_file.read_text()
    ):
        prefix = match.group(1)
        if prefix and prefix != current_home:
            foreign.add(prefix)
    if not foreign:
        return

    click.secho(
        "\n".join(
            [
                "",
                "Refusing to rewrite the docker-compose file from inside a container.",
                "",
                f"  paths in the existing file: {', '.join(sorted(foreign))}",
                f"  home of this process:       {current_home}",
                "",
                "Bind mount sources are resolved by the docker daemon on the host.",
                "Rewriting them from in here would point every mount at a path that",
                "does not exist there - the containers would come up without their",
                "code and the instance would stop answering.",
                "",
                "Run this command on the host instead. Commands that only talk to a",
                "running instance (odoo shell, psql, robot run, ORM access) are fine",
                "from in here.",
                "",
                "If you really know better, set ZODOO_ALLOW_CONTAINER_RECONFIG=1.",
                "",
            ]
        ),
        fg="red",
    )
    sys.exit(-1)


def _dump_yamlcompose(config, yamlcompose):
    _abort_if_rewriting_from_foreign_container(config, yamlcompose)
    dest_file = config.files["docker_compose"]
    from .tools import atomic_write

    with atomic_write(dest_file) as file:
        file.write_text(_yamldump(yamlcompose))


def _export_container_buildsettings(ctx, config, yamlcompose):
    from .lib_cached_build import get_container_settings

    buildsettings = get_container_settings(config)

    content = []
    for key in sorted(buildsettings.keys()):
        value = buildsettings[key]
        content.append(f'export {key}="{value}"')
    content = "\n".join(content) + "\n"
    for service in yamlcompose["services"]:
        if "build" in yamlcompose["services"][service]:
            if isinstance(yamlcompose["services"][service]["build"], str):
                path = Path(yamlcompose["services"][service]["build"])
                if path.is_file():
                    path = path.parent
            else:
                context = (
                    yamlcompose["services"][service]["build"] or {}
                ).get("context")
                if context:
                    path = Path(context)
                else:
                    raise NotImplementedError(
                        f"Could not determine build path for service {service}"
                    )
            filepath = path / "buildsettings.env"
            try:
                filepath.write_text(content)
                __assure_gitignore(path / ".gitignore", filepath.name)
            except PermissionError:
                pass  # read-only images dir on CI runners


def _copy_zodoo_src(ctx, config):
    src = config.dirs["images"] / "zodoo" / "src"
    dest = config.dirs["run.build.odoo"] / "zodoo_src"
    sync_folder(src, dest, excludes=[".git"])


def _fix_dockercompose_config(config, yamlcompose):
    pass

    for service_name in yamlcompose["services"]:
        service = yamlcompose["services"][service_name]

        # docker 23 makes repititions
        if service.get("profiles"):
            service["profiles"] = list(set(service["profiles"]))

    _dump_yamlcompose(config, yamlcompose)


def _copy_all_dockerfiles_to_run_dir_and_set_dockerfile_in_dockercompose(
    config,
    yamlcompose,
):
    pass

    images_dir = config.dirs["images"]
    to_del = set()

    dockerfiles_set = {}

    for service_name in yamlcompose["services"]:
        service = yamlcompose["services"][service_name]
        if service.get("image") and not service.get("build"):
            continue
        buildcontext = service.get("build", {}).get("context")
        if not buildcontext:
            buildcontext = images_dir / service_name
        if "build" not in service:
            service["build"] = {
                "context": buildcontext,
                "args": {},
            }

        delete_source = False
        if service.get("build", {}).get("dockerfile"):
            src_dockerfile = Path(service["build"]["dockerfile"])
            if not str(src_dockerfile).startswith("/"):
                src_dockerfile = Path(buildcontext) / src_dockerfile
        else:
            src_dockerfile = Path(service["build"]["context"]) / "Dockerfile"
        delete_source = str(src_dockerfile).startswith(str(config.dirs["run"]))
        trgt_dockerfile = config.dirs["run"] / "Dockerfiles" / service_name
        trgt_dockerfile.parent.mkdir(parents=True, exist_ok=True)
        src = src_dockerfile.read_text()
        hash_value = get_hash(src)
        if hash_value in dockerfiles_set:
            trgt_dockerfile = dockerfiles_set[hash_value]
            if config.verbose:
                click.secho(
                    f"Reusing dockerfile for service {service_name}",
                    fg="yellow",
                )
        else:
            dockerfiles_set[hash_value] = trgt_dockerfile
        src = _replace_docker_snippets(config, src)
        src = _remove_if_lines(config, src)
        trgt_dockerfile.write_text(src)
        if delete_source:
            to_del.add(src_dockerfile)
        service["build"]["dockerfile"] = str(trgt_dockerfile)
    [x.unlink() for x in to_del]


def _remove_if_lines(config, dockerfilecontent):
    # lines marked with comments like ...... # zodoo-if: DISABLE_VERIFY_PEER_HOST
    lines = dockerfilecontent.splitlines()
    lines2 = []
    for line in lines:
        if "# zodoo-if:" in line:
            condition = line.split("# zodoo-if:")[1].strip()
            value = getattr(config, condition.lower(), None)
            value = value not in ["0", 0, "false", False, None, ""]
            if not value:
                continue
        lines2.append(line)
    return "\n".join(lines2)


def _replace_docker_snippets(config, dockerfilecontent):
    counter = 0
    plain_snippets = {}
    for snippet in (config.dirs["images"] / "common_snippets").glob("*"):
        content = "\n".join(
            remove_comments_not_snippets(snippet.read_text().splitlines())
        )
        plain_snippets[snippet.name.upper()] = content

    while "#___SNIPPET" in dockerfilecontent:
        counter += 1
        for snippet, content in plain_snippets.items():
            name = f"#___SNIPPET_{snippet}___"
            dockerfilecontent = dockerfilecontent.replace(name, content)
        if counter > 100:
            import re

            snippets = "\n".join(
                map(str, re.findall(r"#___SNIPPET_.*", dockerfilecontent))
            )
            raise RecursionError(f"Not resolved or endless loop: ", snippets)
    dockerfilecontent = dockerfilecontent.replace(
        "___PROJECTNAME___", "___PROJECT_NAME___"
    )
    dockerfilecontent = dockerfilecontent.replace(
        "___PROJECT_NAME___", config.project_name
    )
    return dockerfilecontent


def _redo_if_settings_missing(ctx, config):
    pass

    # settings = MyConfigParser(config.files["settings"])
    # if not settings.get("APT_PROXY_IP"):
    #     if settings.get("RUN_APT_CACHER") in ["1", ""]:
    #         abort("Please setup apt cacher host first. And pypi cacher.")


def _download_images(config, images_url):
    pass

    click.secho("--------------------------------------------------")
    click.secho("Zodoo Status", fg="green", bold=True)
    click.secho("--------------------------------------------------")

    if not config.dirs["images"].exists():
        click.secho("Please install zodoo now with:", fg="red")
        click.secho(
            "bash <(curl -fsSL https://raw.githubusercontent.com/zebroo-tools/zodoo/refs/heads/main/install.sh)"
        )
        sys.exit(-1)
    if config.ODOO_IMAGES_BRANCH:
        click.secho("The setting ODOO_IMAGES_BRANCH is obsolete.")
        click.secho("Please remove it.")
        sys.exit(-1)

    branch = subprocess.check_output(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=config.dirs["images"],
        encoding="utf-8",
    ).strip()
    sha = subprocess.check_output(
        ["git", "log", "-n1", "--pretty=format:%H"],
        cwd=config.dirs["images"],
        encoding="utf-8",
    ).strip()
    click.secho("--------------------------------------------------")
    click.secho(f"Branch: {branch}", fg="yellow")
    click.secho(f"SHA: {sha}", fg="yellow")
    if subprocess.check_output(
        ["git", "diff", "--stat"], cwd=config.dirs["images"]
    ).strip():
        click.secho(f"{config.dirs['images']} is dirty", fg="red")
    else:
        click.secho(f"Clean repository", fg="yellow")
    click.secho("--------------------------------------------------")
    if os.getenv("SUDO_UID"):
        subprocess.check_call(["chown", "-R", whoami(), config.dirs["images"]])
    time.sleep(1.0)


def _prepare_filesystem(config):
    from .myconfigparser import MyConfigParser
    from .settings import host_owner_uid

    fileconfig = MyConfigParser(config.files["settings"])
    for subdir in ["config", "sqlscripts", "debug", "proxy"]:
        path = config.dirs["run"] / subdir
        _makedirs(path)
        __try_to_set_owner(
            host_owner_uid(fileconfig),
            path,
        )
    # postgres.logs is bind-mounted on every platform (postgres/docker-compose.yml);
    # postgres.socket only on Linux (postgres/docker-compose.platform_linux.yml).
    # Docker Desktop will auto-create a missing bind-mount source as an empty
    # *file* on macOS/Windows, which then fails the container with
    # "not a directory" or breaks `mkdir -p /logs` in postgres/run.sh.
    cross_platform_dirs = ["postgres.logs"]
    linux_only_dirs = (
        ["postgres.socket"] if platform.system() == "Linux" else []
    )
    for dirname in cross_platform_dirs + linux_only_dirs:
        dir_path = config.dirs["run"] / dirname
        if dir_path.exists() and not dir_path.is_dir():
            dir_path.unlink()
        dir_path.mkdir(parents=True, exist_ok=True)


def get_db_name(db, project_name):
    db = db or project_name

    if db and db[0] in "0123456789":
        db = "db" + db
    for c in "?:/*\\!@#$%^&*()-.":
        db = db.replace(c, "_")
    db = db.lower()
    return db


def setup_settings_file(ctx, config, db, demo, ODOO_VERSION, **forced_values):
    """
    Cleans run/settings and sets minimal settings;
    Puts default values in settings.d to override any values
    """
    from .myconfigparser import MyConfigParser

    settings = MyConfigParser(config.files["settings"])
    vals = {}
    vals["DBNAME"] = get_db_name(db, config.project_name)
    if demo:
        vals["ODOO_DEMO"] = "1" if demo else "0"

    # # take PYTHON VERSION from MANIFEST
    m = MANIFEST()
    for k, v in m.get("settings", {}).items():
        settings[k] = v

    # at end:
    vals.update(forced_values)
    for k, v in vals.items():
        if settings.get(k, "") != v:
            settings[k] = v
            settings.write()


def _iterate_services(config, yml):
    def sort(value):
        order = int(value[1].get("labels", {}).get("compose.order", 99999999))
        return order

    yield from sorted(yml["services"].items(), key=sort)


def _after_compose_is_fatal(config, hook_file):
    """Only the odoo image hook is mandatory.

    It computes the project requirements (build arg
    ODOO_PROJECT_REQUIREMENTS), the odoo configuration, logging, proxy and
    resource limits - an image built after it failed silently misses all of
    that. The other hooks are auxiliary (syncing helper scripts) and may fail
    on CI runners with read-only image dirs without breaking the image.
    """
    odoo_hook_dir = Path(config.dirs["images"]) / "odoo"
    return Path(hook_file).resolve().parent == odoo_hook_dir.resolve()


def _execute_after_compose(config, yml):
    """
    execute local __oncompose.py scripts
    """
    from .myconfigparser import MyConfigParser
    from .module_tools import Modules, Module

    settings = MyConfigParser(config.files["settings"])
    modules = Modules()
    visited = set()
    globals = dict(
        Modules=modules,
        tools=tools,
        module_tools=module_tools,
        Module=None,
    )

    for service_name, service in _iterate_services(config, yml):
        ignored_paths = list(map(Path, map(os.path.expanduser, ["~/.odoo"])))
        for label in service["labels"].keys():
            if not label.startswith("source.path."):
                continue
            path = Path(service["labels"][label]).parent
            if path in ignored_paths:
                continue
            for module in path.rglob("__after_compose.py"):
                if module.is_dir():
                    continue
                if module in visited:
                    continue
                visited.add(module)
                spec = importlib.util.spec_from_file_location(
                    "dynamic_loaded_module",
                    str(module),
                )
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                started = arrow.get()
                globals["Module"] = Module
                try:
                    module.after_compose(
                        config,
                        settings,
                        yml,
                        globals,
                    )

                except Exception as ex:
                    msg = traceback.format_exc()
                    if _after_compose_is_fatal(config, module.__file__):
                        click.secho(msg)
                        abort(
                            f"after_compose failed: {module.__file__}\n"
                            "The compose file would lack the project "
                            "requirements and the odoo configuration, so "
                            "no image may be built from it."
                        )
                    click.secho(
                        f"Warning: after_compose failed: {module.__file__}",
                        fg="yellow",
                    )
                    click.secho(msg)

                duration = (arrow.get() - started).total_seconds()
                if duration > 2 and config.verbose:
                    click.secho(
                        f"Processing took {module} seconds", fg="yellow"
                    )

    settings.write()
    return yml


def _execute_after_settings(config):
    """
    execute local __oncompose.py scripts
    """
    from .myconfigparser import MyConfigParser

    import glob as _glob

    settings = MyConfigParser(config.files["settings"])
    for module_path in _glob.glob(
        str(config.dirs["images"] / "**" / "__after_settings.py"),
        recursive=True,
    ):
        module = Path(module_path)
        if module.is_dir():
            continue
        spec = importlib.util.spec_from_file_location(
            "dynamic_loaded_module",
            str(module),
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.after_settings(settings, config=config)
        settings.write()


def _load_zodooignore(customs_dir):
    """Load .zodooignore patterns from project root.

    Returns a list of glob patterns. Files matching any pattern
    (relative to customs_dir) will be excluded from compose file discovery.
    """

    ignorefile = customs_dir / ".zodooignore"
    if not ignorefile.exists():
        return []
    patterns = []
    for line in ignorefile.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line)
    return patterns


def _is_zodooignored(filepath, customs_dir, patterns):
    """Check if a file path matches any .zodooignore pattern."""
    import fnmatch

    if not patterns:
        return False
    try:
        rel = str(filepath.resolve().relative_to(customs_dir.resolve()))
    except ValueError:
        return False
    for pattern in patterns:
        if fnmatch.fnmatch(rel, pattern):
            return True
    return False


def _prepare_yml_files_from_template_files(
    config, additional_docker_configuration_files=None
):
    # replace params in configuration file
    # replace variables in docker-compose;
    from . import odoo_config

    # python: find all configuration files from machines folder; extract sort
    # by manage-sort flag and put file into run directory
    # only if RUN_parentpath like RUN_ODOO is <> 0 include the machine
    #
    # - also replace all environment variables
    _files = []

    manifest = MANIFEST()
    customs_dir = odoo_config.customs_dir()
    zodooignore_patterns = _load_zodooignore(customs_dir)
    for dir in [
        config.dirs["images"],
        customs_dir,
        Path("/etc/odoo/"),
    ]:
        if not dir.exists():
            continue
        if dir.is_file():
            _files += [dir]
        else:
            for file in bashfind(dir, "docker-compose*.yml"):
                ignore = False
                if dir == customs_dir:
                    ignore = str(
                        file.relative_to(customs_dir)
                    ) in manifest.get("ignore_compose_files", [])

                if not ignore and _is_zodooignored(
                    file, customs_dir, zodooignore_patterns
                ):
                    ignore = True

                if not ignore:
                    _files.append(file)

    if config.restrict and config.restrict.get("docker-compose"):
        _files += config.restrict["docker-compose"]
    else:
        for d in [
            config.files["project_docker_compose.local"],
            config.files["project_docker_compose.home"],
            config.files["project_docker_compose.home.project"],
        ]:
            if not d.exists():
                if config.verbose:
                    click.secho(
                        f"Hint: you may use configuration file {d}",
                        fg="magenta",
                    )
                continue
            if d.is_file():
                _files.append(d)
            else:
                [
                    _files.append(x) for x in d.glob("docker-compose*.yml")
                ]  # not recursive

    if additional_docker_configuration_files:
        for file in additional_docker_configuration_files:
            file = Path(os.path.expanduser(file))
            if not file.exists():
                raise Exception(f"File {file} does not exist")
            file = file.absolute()
            _files += [file]

    _files2 = []
    for x in _files:
        if x in _files2:
            continue
        _files2.append(x)
    _files = _files2
    del _files2

    yamlcompose = _prepare_docker_compose_files(
        config, config.files["docker_compose"], _files
    )
    return yamlcompose


def __resolve_custom_merge(whole_content, value):
    for k in list(value.keys()):
        if k == "__custom_merge":
            insert = whole_content["services"][value[k]]
            dict_merge(value, insert)
            value.pop(k)
            continue

        if isinstance(value[k], dict):
            __resolve_custom_merge(whole_content, value[k])
        elif isinstance(value[k], list):
            for item in value[k]:
                if isinstance(item, dict):
                    __resolve_custom_merge(whole_content, item)
    return whole_content


def __anchor_relative_build_context(service, base_dir):
    """Make a relative docker ``build`` context absolute (anchored to the
    fragment's own directory).

    Fragments are later copied into a throw-away temp dir before
    ``docker compose config`` runs; a relative context (e.g. ``build: .``)
    would otherwise resolve against that temp dir and point at a path that
    is gone once the temp dir is cleaned up. Contexts that are already
    absolute or still contain an unresolved ``$``-variable are left as-is.
    """
    build = service.get("build")

    def _relative(value):
        return (
            isinstance(value, str)
            and value.strip()
            and not value.startswith("/")
            and "$" not in value
        )

    if isinstance(build, str):
        if _relative(build):
            service["build"] = str((base_dir / build).resolve())
    elif isinstance(build, dict):
        context = build.get("context")
        if context is None:
            build["context"] = str(base_dir.resolve())
        elif _relative(context):
            build["context"] = str((base_dir / context).resolve())


def __get_sorted_contents(paths):
    import yaml

    contents = []
    for path in paths:
        # now probably not needed anymore
        content = path.read_text()

        if "manage-order" not in content:
            order = "99999999"
        else:
            order = (
                content.split("manage-order")[1]
                .split("\n")[0]
                .replace(":", "")
                .strip()
            )
        order = int(order)

        yaml_content = yaml.safe_load(content)
        # apply the first order as label do sort after compose by that
        for service_name, service in (
            (yaml_content or {}).get("services", {}) or {}
        ).items():
            service.setdefault("labels", {})
            service["labels"].setdefault("compose.order", int(order))
            service["labels"][f"source.path.{path}"] = str(path)
            __anchor_relative_build_context(service, path.parent)
        contents.append((order, yaml_content, path))

    contents = list(map(lambda x: x[1], sorted(contents, key=lambda x: x[0])))
    return contents


def __set_environment_in_services(content):
    for service in content.get("services", []) or []:
        service = content["services"][service]
        service.setdefault("env_file", [])
        if isinstance(service["env_file"], str):
            service["env_file"] = [service["env_file"]]

        file = "$HOST_RUN_DIR/settings"
        if not [x for x in service["env_file"] if x == file]:
            if service.get("labels", {}).get(
                "odoo_framework.apply_env", "1"
            ) not in [
                0,
                "0",
                "false",
                "False",
            ]:
                service["env_file"].append(file)

        service.setdefault("environment", [])


def post_process_complete_yaml_config(config, yml):
    """
    This is after calling docker-compose config, which returns the
    complete configuration.
    """

    _set_yaml_version(yml, config)

    # set variable project name:
    for service in yml["services"]:
        yml["services"][service].setdefault("environment", {})
        yml["services"][service]["environment"][
            "project_name"
        ] = config.project_name

    # remove restart policies, if not restart allowed:
    if not config.restart_containers:
        for service in yml["services"]:
            if "restart" in yml["services"][service]:
                yml["services"][service].pop("restart")

    # Ensure build args dict exists for all services with a build section.
    # Note: TARGETARCH is automatically provided by Docker BuildKit based on
    # the target platform - do not set it explicitly as a build arg.
    for service_name, service in yml["services"].items():
        if not service.get("build", False):
            continue
        service["build"].setdefault("args", {})

    # set container name to service name (to avoid dns names with _1)
    for service in yml["services"]:
        yml["services"][service][
            "container_name"
        ] = f"{config.project_name}_{service}"
        # yml['services'][service]['hostname'] = service # otherwise odoo pgcli does not work

    # set label from configuration settings starting with DOCKER_LABEL=123
    for service in yml["services"]:
        service = yml["services"][service]
        for key in service.get("environment", []):
            if key.startswith("DOCKER_LABEL_"):
                label_name = key[len("DOCKER_LABEL_") :]
                label_value = service["environment"][key]
                service.setdefault("labels", {})
                service["labels"][label_name] = label_value

    if config.REGISTRY:
        from .lib_docker_registry import _rewrite_compose_with_tags

        _rewrite_compose_with_tags(config, yml)

    return yml


def __run_docker_compose_config(config, contents, env):
    import yaml

    temp_path = Path(tempfile.mkdtemp())

    try:
        files = []
        all_profiles = set()
        for i, content in enumerate(contents):
            file_path = temp_path / f"docker-compose-{str(i).zfill(5)}.yml"
            for service in content.get("services", []) or {}:
                content["services"][service].setdefault("profiles", ["auto"])
                for profile in content["services"][service].get(
                    "profiles", []
                ):
                    all_profiles.add(profile)

            file_content = _yamldump(content)
            file_path.write_text(file_content)
            files.append(file_path)
            del file_path

        def buildcmd(files):
            from .consts import _resolve_docker_compose_bin

            dc_bin = _resolve_docker_compose_bin()
            if not dc_bin:
                from .tools import abort

                abort(
                    "Neither 'docker compose' nor 'docker-compose' found in PATH."
                )
            cmdline = list(dc_bin)
            cmdline += ["-p", config.project_name]
            for profile in all_profiles:
                cmdline += ["--profile", profile]
            for file_path in files:
                cmdline += [
                    "-f",
                    file_path,
                ]
            cmdline += ["config"]
            return cmdline

        cmdline = buildcmd(files)
        d = deepcopy(os.environ)
        d.update(env)

        # set current user id and docker group for probable dinds
        try:
            d["DOCKER_GROUP_ID"] = str(grp.getgrnam("docker").gr_gid)
        except KeyError:
            d["DOCKER_GROUP_ID"] = "0"
        d.setdefault("DOCKER_BUILDKIT", DOCKER_BUILDKIT_DEFAULT)

        content = []
        for k, v in d.items():
            content.append(f"export {k}={v}")
        content.append(" ".join(map(str, cmdline)))
        (temp_path / "cmd").write_text("\n".join(content))
        proc = None
        try:
            proc = subprocess.run(
                cmdline,
                cwd=temp_path,
                env=d,
                capture_output=True,
                check=True,
                text=True,
            )
            conf = proc.stdout
        except subprocess.CalledProcessError:
            # find culprit
            for i in range(len(files)):
                file = files[i]
                cmdline2 = buildcmd(files[: i + 1])
                try:
                    click.secho(f"Testing {file}...", fg="green")
                    conf = subprocess.check_output(
                        cmdline2, cwd=temp_path, env=d
                    )
                except subprocess.CalledProcessError:
                    click.secho(f"{file}:\n", fg="yellow")
                    click.secho(file.read_text())
                    break

            conf = subprocess.check_output(cmdline, cwd=temp_path, env=d)
        conf = yaml.safe_load(conf)
        return conf

    finally:
        try:
            if temp_path.exists():
                __rmtree(config, temp_path)
        except Exception:
            pass


def dict_merge(dct, merge_dct):
    """Recursive dict merge. Inspired by :meth:``dict.update()``, instead of
    updating only top-level keys, dict_merge recurses down into dicts nested
    to an arbitrary depth, updating keys. The ``merge_dct`` is merged into
    ``dct``.
    :param dct: dict onto which the merge is executed
    :param merge_dct: dct merged into dct
    :return: None
    """

    def _make_dict_if_possible(d, k):
        if k not in d:
            return
        if isinstance(d[k], list) and all(isinstance(x, str) for x in d[k]):
            new_d = {}
            for list_item in d[k]:
                if "=" in list_item:
                    key, value = list_item.split("=")
                elif ":" in list_item:
                    key, value = list_item.split(":", 1)
                else:
                    key, value = list_item, None
                new_d[key] = value
            d[k] = new_d

    for k, v in merge_dct.items():
        # handle
        # environment:
        #   A: B
        #   - A=B

        _make_dict_if_possible(merge_dct, k)

        if k in dct and not dct[k] and isinstance(merge_dct[k], dict):
            dct[k] = {}

        if (
            k in dct
            and isinstance(dct[k], dict)
            and isinstance(merge_dct[k], collections.abc.Mapping)
        ):
            dict_merge(dct[k], merge_dct[k])
        else:
            # merging lists of tuples and lists
            if k in dct:
                _make_dict_if_possible(dct, k)

            if k not in dct:
                dct[k] = merge_dct[k]


def _prepare_docker_compose_files(config, dest_file, paths):
    from .myconfigparser import MyConfigParser

    if not dest_file:
        raise Exception("require destination path")

    myconfig = MyConfigParser(config.files["settings"])
    env = dict(map(lambda k: (k, myconfig.get(k)), myconfig.keys()))

    paths = list(filter(lambda x: _use_file(config, x), paths))
    if config.verbose:
        click.secho(f"\nUsing docker-compose files:", fg="green", bold=True)
        for path in paths:
            click.secho(str(path), fg="green")
            del path

    # make one big compose file
    contents = __get_sorted_contents(paths)
    contents = list(_apply_variables(config, contents, env))
    _explode_referenced_machines(contents)
    _fix_contents(contents)

    # call docker compose config to get the complete config
    content = __run_docker_compose_config(config, contents, env)
    content = post_process_complete_yaml_config(config, content)
    content = _execute_after_compose(config, content)
    create_directories(config, content)
    return content


def create_directories(config, content):
    """
    create all host directories for volumes
    """
    for service_name in content["services"]:
        service = content["services"][service_name]
        for volume in service.get("volumes", []) or []:
            if isinstance(volume, str):
                parts = volume.split(":")
                host_path = parts[0]
            elif isinstance(volume, dict):
                if volume.get("type") != "bind":
                    continue
                host_path = volume.get("source")
                if not host_path:
                    continue
            else:
                continue
            if host_path.startswith("/"):
                host_path = Path(host_path)
            else:
                raise NotImplementedError(host_path)
            if not host_path.exists():
                try:
                    if host_path.suffix and host_path.suffix not in (
                        ".socket",
                        ".logs",
                    ):
                        host_path.parent.mkdir(parents=True, exist_ok=True)
                        host_path.touch()
                    else:
                        host_path.mkdir(parents=True, exist_ok=True)
                except (PermissionError, OSError):
                    # Some bind sources are resolved by the docker daemon, not
                    # on the host: the docker socket, and Linux system paths
                    # such as /sys, /proc, /dev and /var/lib/docker that
                    # monitoring sidecars (cadvisor, node-exporter) mount.
                    # On Docker Desktop for Mac/Windows these do not exist on
                    # the host and cannot be created (/ is read-only); the
                    # daemon mounts them from its VM. Skip here and let `up`
                    # surface any genuine problem.
                    sp = str(host_path)
                    if "docker.sock" in sp or sp.startswith(
                        ("/sys", "/proc", "/dev", "/var/lib/docker")
                    ):
                        continue
                    raise


def _fix_contents(contents):
    services_with_build = set()
    for content in contents:
        services = content.get("services", []) or []
        for servicename in list(services):
            service = services[servicename]
            # turn {"env_file": {"FILE1": null} --> ["FILE1"]
            if "env_file" in service:
                if isinstance(service["env_file"], dict):
                    service["env_file"] = list(service["env_file"].keys())

            if service.get("image") or service.get("build"):
                services_with_build.add(servicename)

    for content in contents:
        services = content.get("services", []) or []
        for servicename in list(services):
            if servicename not in services_with_build:
                services.pop(servicename, None)


def _explode_referenced_machines(contents):
    """
    with:
    service:
        machine:
            labels:
                compose.merge: service-name

    a service is referenced; this service is copied in its own file to match later that reference by its service
    name in docker compose config
    """

    needs_explosion = {}

    for content in contents:
        for service in content.get("services", []) or []:
            labels = content["services"][service].get("labels")
            if labels:
                if labels.get("compose.merge"):
                    needs_explosion.setdefault(labels["compose.merge"], set())
                    needs_explosion[labels["compose.merge"]].add(service)

    for content in contents:
        for explode, to_explode in needs_explosion.items():
            if explode in (content.get("services", []) or []):
                for to_explode in to_explode:
                    if to_explode in content["services"]:
                        src = deepcopy(content["services"][explode])
                        dict_merge(src, content["services"][to_explode])
                    else:
                        src = content["services"][explode]
                    content["services"][to_explode] = src


def _set_yaml_version(content, config):
    if get_docker_version()[0] < 26:
        content["version"] = config.YAML_VERSION
    else:
        content.pop("version", None)


def _apply_variables(config, contents, env):
    import yaml

    # add static yaml content to each machine
    default_network = yaml.safe_load(
        config.files["config/default_network"].read_text()
    )

    # extract further networks
    for content in contents:
        if not content:
            continue

        if isinstance(content, str):
            from .tools import abort

            abort(f"Invalid content {content}")
        for networkname, network in content.get("networks", {}).items():
            default_network["networks"][networkname] = network

        _set_yaml_version(content, config)

        # set settings environment and the override settings after that
        __set_environment_in_services(content)
        content["networks"] = copy.deepcopy(default_network["networks"])

        content = _yamldump(content)
        content = __replace_all_envs_in_str(content, env)
        content = yaml.safe_load(content)
        yield content


@composer.command(name="toggle-settings")
@pass_config
@click.pass_context
def toggle_settings(ctx, config):
    import inquirer

    if not __running_as_root_or_sudo():
        click.echo("Please run as root:")
        click.echo("sudo -E odoo toggle")
        sys.exit(1)
    from . import MyConfigParser

    myconfig = MyConfigParser(config.files["settings"])
    config_local = MyConfigParser(config.files["settings_etc_default_file"])

    choices = [
        "DEVMODE",
    ]
    default = []

    for key in sorted(myconfig.keys()):
        if key.startswith("RUN_"):
            choices.append(key)

    for choice in choices:
        if myconfig[choice] == "1":
            default.append(choice)

    questions = [
        inquirer.Checkbox(
            "run",
            message="What services to run? {}/{}".format(
                config.customs, config.dbname
            ),
            choices=choices,
            default=default,
        )
    ]
    answers = inquirer.prompt(questions)

    if not answers:
        return
    for option in choices:
        config_local[option] = "1" if option in answers["run"] else "0"
    config_local.write()

    Commands.invoke(ctx, "reload")


def _use_file(config, path):

    def platform_matches():
        if any(x for x in path.parts if "platform_" in x):
            splatform = platform.system().lower()
            if on_windows_wsl():
                splatform = "windows"
            pl = f"platform_{splatform}"
            if not any(pl in x for x in path.parts):
                return False
        return True

    def check():
        if "etc" in path.parts:
            return True
        if "NO-AUTO-COMPOSE" in path.read_text():
            return False
        if "images" in path.parts:
            if not getattr(config, f"run_{path.parent.name}") and not any(
                ".run_" in x for x in path.parts
            ):
                return False
            if not any(".run_" in x for x in path.parts) and not any(
                ".!run_" in x for x in path.parts
            ):
                # allower postgres/docker-compose.yml
                if not platform_matches():
                    return False
                return True

            run_key = f"RUN_{path.parent.name}".upper()
            if hasattr(config, run_key) and not getattr(config, run_key):
                return False

        if platform_matches() is not None and not platform_matches():
            return False

        customs_dir = config.customs_dir
        try:
            path.relative_to(customs_dir)
        except ValueError:
            pass
        else:
            if ".run_" not in path.name:
                return True

        # requires general run:
        if (
            getattr(config, f"run_{path.parent.name}")
            or "run_" in path.name
            or "!run_" in path.name
        ):
            run = list(
                filter(
                    lambda x: x.startswith("run_"),
                    [y for x in path.parts for y in x.split(".")],
                )
            )
            for run in run:
                if getattr(config, run):
                    return True
                if getattr(config, run.lower().replace("run_", "")):
                    # make run_devmode possible; in config is only devmode set
                    return True
            run = filter(
                lambda x: x.startswith("!run_"),
                [y for x in path.parts for y in x.split(".")],
            )
            for run in run:
                if not getattr(config, run):
                    return False
                if getattr(config, run.lower().replace("run_", "")):
                    return False
            return False

        if path.absolute() == config.files["docker_compose"].absolute():
            return False
        if str(path.absolute()).startswith(
            str(config.files["docker_compose"].parent.absolute())
        ):
            return False

        return True

    res = check()
    if not res:
        if config.verbose:
            click.secho(f"ignoring file: {path}", fg="yellow")
    return res


def _zodoo_embed_active(config):
    """True iff zodoo source should be baked into the project image.

    Default off — zodoo source is bind-mounted at runtime so CLI-source-only
    updates don't trigger image rebuilds. ``odoo bakery bake`` flips this to
    ``1`` to produce self-contained k8s/AWS images.
    """
    return str(getattr(config, "ZODOO_EMBED", "") or "").strip() in (
        "1",
        "true",
        "True",
    )


_PACK_LIBS_BLOCK = re.compile(
    r"^# MARKER PACK_LIBS BEGIN$.*?^# MARKER PACK_LIBS END$\n?",
    re.MULTILINE | re.DOTALL,
)


def _strip_pack_libs_block(dockerfile_text):
    """Drop the venv + /usr/share packing from a bakery Dockerfile.

    Packed images unpack themselves on every start into the root
    filesystem, which fails on a read-only root filesystem (k8s/AWS).
    Bakery images therefore keep both directories unpacked.
    """
    return _PACK_LIBS_BLOCK.sub("", dockerfile_text)


def _merge_odoo_dockerfile(config, yamlcompose):
    """
    If customs contains dockerfile, then append their execution
    in the main dockerfile of odoo

    When ``odoo/config/<v>/Dockerfile.base`` exists for the current
    version, the project Dockerfile is generated from
    ``odoo/config/Dockerfile.project.template`` with ``ARG BASE_TAG``
    set to the resolved base image tag (the base itself is built later,
    in :func:`zodoo.lib_control_with_docker.do_build`). Otherwise the
    legacy monolithic per-version Dockerfile is used.
    """
    from .lib_base_image import compute_base_inputs

    sync_folder(
        config.dirs["images"] / "odoo",
        config.dirs["run.build.odoo"],
    )

    base_inputs = compute_base_inputs(config)
    use_base_split = base_inputs is not None

    dockerfile1 = None
    for service_name in yamlcompose["services"]:
        service = yamlcompose["services"][service_name]
        dockerfile = service.get("build", {})
        if isinstance(dockerfile, str):
            continue
        dockerfile = dockerfile.get("dockerfile")
        if not dockerfile:
            continue
        # Match the odoo service by name (not by path) so both the legacy
        # odoo/images/odoo path and the newer Dockerfiles/odoo generated path
        # are handled correctly.
        if service_name == "odoo" or "odoo/images/odoo" in dockerfile:
            shutil.copy(dockerfile, config.files["odoo_docker_file"])
            dockerfile1 = dockerfile
            service["build"]["dockerfile"] = str(
                config.files["odoo_docker_file"]
            )
        del dockerfile

    # copy dockerfile to new location
    if dockerfile1:
        if use_base_split:
            project_template = (
                config.dirs["images"]
                / "odoo"
                / "config"
                / "Dockerfile.project.template"
            )
            click.secho(
                f"Using base-split Dockerfile template "
                f"({project_template}) on top of base tag "
                f"{base_inputs['tag']}",
                fg="cyan",
            )
            template_text = project_template.read_text()
            # Bake the resolved base tag into the ARG default so the
            # compose build does not need to know about it.
            dockerfilecontent = template_text.replace(
                "ARG BASE_TAG\n",
                f"ARG BASE_TAG={base_inputs['tag']}\n",
                1,
            )
        else:
            click.secho(
                f"Copying {dockerfile1} to "
                f"{config.files['odoo_docker_file']}"
            )
            dockerfilecontent = Path(dockerfile1).read_text()
        config.files["odoo_docker_file"].write_text(dockerfilecontent)
        appendix_dir_root = (
            config.dirs["run.build.odoo"] / "Dockerfile.appendix.dir"
        )
        if appendix_dir_root.exists():
            shutil.rmtree(appendix_dir_root)

        for file in bashfind(config.WORKING_DIR, "Dockerfile.appendix"):
            dir = file.parent
            appendix = file.read_text()
            del file
            file = config.files["odoo_docker_file"]
            content = file.read_text() + "\n" + appendix
            content = content.replace("${PROJECT_NAME}", config.project_name)
            file.write_text(content)
            # probably a dir?
            dest = appendix_dir_root / dir.name
            if dest.exists() and dest.is_file():
                dest.unlink()
            dest.mkdir(parents=True, exist_ok=True)
            for part in dir.iterdir():
                if part.is_file():
                    shutil.copy(part, dest)
                else:
                    shutil.copytree(part, dest / part.name)

        # Merge in common.docker.
        # Base-split path: common.docker is *not* simply appended.
        # Instead, the volatile project-delta block (deb + pip install
        # of the project-specific requirements) is injected INTO
        # common.docker at its `MARKER PROJECT_DELTA_INSERT` slot — that
        # slot sits AFTER the static zodoo-CLI install (so the ~25
        # static layers above stay cache-stable when a new project pip
        # dep arrives) and BEFORE the destructive cleanup that wipes
        # /var/lib/dpkg (so apt still works for the project deb install).
        # The merged common-docker text then replaces the
        # `MARKER COMMON_STATIC` slot in Dockerfile.project.template.
        # Legacy monolithic path (Odoo <18, or version without
        # Dockerfile.base): no marker, append at the end — the volatile
        # pip-install layer already sits at the very bottom of the
        # per-version Dockerfile.
        odoo_docker_file = config.files["odoo_docker_file"]
        common = config.dirs["images"] / "odoo" / "config" / "common.docker"
        ODOO_VERSION = str(MANIFEST()["version"]).split(".")[0]
        if float(ODOO_VERSION) >= 14.0:
            common_text = common.read_text()
            if use_base_split:
                # The base-split project Dockerfile has only one named
                # stage (`project`) before common.docker is merged. The
                # legacy flatten copies from stage index 2; rewrite that
                # reference to the named project stage.
                common_text = common_text.replace(
                    "COPY --from=2 / /", "COPY --from=project / /"
                )
                # Inject the project-delta block where common.docker has
                # its `MARKER PROJECT_DELTA_INSERT` placeholder.
                if "# MARKER PROJECT_DELTA_INSERT" in common_text:
                    common_text = common_text.replace(
                        "# MARKER PROJECT_DELTA_INSERT",
                        _PROJECT_DELTA_BLOCK,
                        1,
                    )
                else:
                    # No insertion point — fall back to appending the
                    # delta block at the end of common.docker. The build
                    # will succeed but cleanup will run BEFORE the
                    # project deb install (which then fails — but that
                    # only triggers if the user has a stale common.docker
                    # without the marker, after a partial update).
                    common_text = common_text + "\n" + _PROJECT_DELTA_BLOCK
                current = odoo_docker_file.read_text()
                if "# MARKER COMMON_STATIC" in current:
                    # count=1: a single, deterministic substitution. The
                    # template's own header may *mention* the marker as
                    # plain text — don't substitute those documentation
                    # references.
                    odoo_docker_file.write_text(
                        current.replace(
                            "# MARKER COMMON_STATIC", common_text, 1
                        )
                    )
                else:
                    # Defensive fallback: an older project.template lying
                    # around in the run dir, without the marker. Append at
                    # the end (pre-fix behaviour) so the build still
                    # succeeds — but the cache-friendliness is lost until
                    # `odoo reload` regenerates the template from
                    # ~/.odoo/images.
                    odoo_docker_file.write_text(current + "\n" + common_text)
            else:
                odoo_docker_file.write_text(
                    odoo_docker_file.read_text() + "\n" + common_text
                )

        # When zodoo source is mounted at runtime (default), strip the
        # bakery-only ``#___SNIPPET_ZODOO_EMBED_SOURCE___`` marker so the
        # snippet substitution does not bake zodoo into the image.
        if not _zodoo_embed_active(config):
            odoo_docker_file.write_text(
                odoo_docker_file.read_text().replace(
                    "#___SNIPPET_ZODOO_EMBED_SOURCE___", ""
                )
            )
        else:
            odoo_docker_file.write_text(
                _strip_pack_libs_block(odoo_docker_file.read_text())
            )

        # include source code
        if not config.SRC_EXTRA:
            append_odoo_src(config, odoo_docker_file)

    else:
        # seems to use images from registry; no build section
        pass


def append_odoo_src(config, path):
    linkdir = config.dirs["run.build.odoo"] / "src" / config.project_name
    linkdir.parent.mkdir(parents=True, exist_ok=True)
    # Remove existing symlink or file if necessary
    sync_folder(config.HOST_CUSTOMS_DIR, linkdir, excludes=[".git"])
    _make_world_readable(linkdir)
    # Ownership is set by COPY itself. A separate `RUN chown -R` / `chmod -R`
    # rewrites every file of the source tree into a new overlay layer: on a
    # busy CI runner that took 16+ minutes without any output and doubled the
    # size of the source layer. Read permissions are fixed in the build
    # context above instead.
    content = f"""
RUN mkdir -p /opt/src
COPY --chown=odoo:odoo ./src/{config.project_name} /opt/src
RUN find /opt/src -name .git -type d -exec rm -rf {{}} \\;
    """
    path.write_text(path.read_text() + "\n" + content)


def _make_world_readable(root):
    """Add read permission for everybody (and search permission on
    directories) in the build context, so the copied source is readable
    inside the image no matter which umask the checkout was made with.
    Symlinks are left alone."""
    root = Path(root)
    for dirpath, dirnames, filenames in os.walk(root):
        for name, wanted in [(x, 0o555) for x in dirnames] + [
            (x, 0o444) for x in filenames
        ]:
            entry = Path(dirpath) / name
            if entry.is_symlink():
                continue
            mode = entry.stat().st_mode
            if mode & wanted != wanted:
                entry.chmod(mode | wanted)
    root.chmod(root.stat().st_mode | 0o555)


def _complete_setting_name(ctx, param, incomplete):
    lines = (current_dir / "settings.txt").read_text().splitlines()

    params = []
    for line in lines:
        if not line.strip():
            continue
        try:
            name, doc = line.replace("\t", " ").split(" ", 1)
        except ValueError:
            name = line
            doc = ""
        name = name.strip()
        doc = doc.strip()
        name = name.split("=")[0]
        params.append({"name": name, "doc": doc})

    res = {x["name"].strip() for x in params}
    if incomplete:
        res = list(
            filter(lambda x: x.lower().startswith(incomplete.lower()), res)
        )
    return sorted(res)


# A read argument is a (partial) setting name: letters, digits, underscore,
# not starting with a digit. Lower case stays allowed for `odoo setting port`.
_SETTING_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SETTING_VALUE_WORDS = {"true", "false", "yes", "no"}


def _is_setting_name(name):
    return bool(_SETTING_NAME_RE.match(name)) and (
        name.lower() not in _SETTING_VALUE_WORDS
    )


def _abort_invalid_setting_names(names):
    """Stop when a read argument looks like a value, not like a key.

    Without "=" every argument is a key to look up, so `odoo setting KEY 1`
    used to read two keys and write nothing, without any message.
    """
    names = list(names)
    invalid = [x for x in names if not _is_setting_name(x)]
    if not invalid:
        return
    if len(names) == 2 and _is_setting_name(names[0]) and invalid == names[1:]:
        hint = f"odoo setting {names[0]}={names[1]}"
    else:
        hint = "odoo setting KEY=VALUE"
    abort(
        f"Kein gültiger Name einer Einstellung: {', '.join(invalid)}\n"
        f"Zum Schreiben braucht es ein '=' ohne Leerzeichen. Meintest du:\n"
        f"  {hint}"
    )


@composer.command(
    help=(
        "Read or write settings. Pass KEY=VALUE to write, KEY alone to read. "
        "Without arguments shows all effective settings. "
        "Triggers reload after write unless --no-reload is set.\n\n"
        "Writing NEEDS the equals sign. Without it every argument is read as "
        "a key to look up. An argument that cannot be a key name (a number, "
        "true/false/yes/no, a path, special characters) stops with an error "
        "and the corrected command, so `odoo setting DEVMODE 1` suggests "
        "`odoo setting DEVMODE=1` and writes nothing. A key that is not set "
        "is reported as such.\n\n"
        "Examples:\n\n"
        "  odoo setting DEVMODE=1\n\n"
        "  odoo setting PROXY_PORT\n\n"
        "  odoo setting -u HUB_URL=registry.example.com:443/myproject"
    )
)
@pass_config
@click.pass_context
@click.argument(
    "settings", required=False, shell_complete=_complete_setting_name, nargs=-1
)
@click.option("-R", "--no-reload", is_flag=True)
@click.option(
    "-u", "--user-wide", is_flag=True, help="updates ~/.odoo/settings"
)
@click.option(
    "-s", "--system-wide", is_flag=True, help="updates /etc/odoo/settings"
)
def setting(ctx, config, settings, no_reload, user_wide, system_wide):
    from .myconfigparser import MyConfigParser

    if user_wide:
        file = config.files["user_settings"]
    elif system_wide:
        file = config.files["system_settings"]
    else:
        file = None

    settings_dict = {}

    def _parse_settings():
        mode = None
        for setting in settings:
            value = None
            try:
                key, value = setting.split("=", 1)
                if mode and mode != "write":
                    raise abort("Cannot mix reading and writing settings.")
                mode = "write"

            except ValueError:
                key = setting
                if mode and mode != "readonly":
                    raise abort("Cannot mix reading and writing settings.")
                mode = "readonly"
                settings_dict[key] = None
            key = key.strip()
            if value:
                value = value.strip()
            settings_dict[key] = value
        return mode

    mode = _parse_settings()

    if not settings_dict:
        ctx.invoke(show_effective_settings)
        return

    def _tune_settings():
        for key, value in settings_dict.items():
            if (
                key == "ODOO_PYTHON_VERSION"
                and value
                and len(value.split(".")) == 2
            ):
                value = get_latest_python_patch_version(value)
                click.secho(f"Version {value} will be used.", fg="yellow")
                settings_dict[key] = value
            if value and value.lower() in ["null", "nil", "none"]:
                settings_dict[key] = None

    _tune_settings()

    if mode == "readonly" or mode is None:
        _abort_invalid_setting_names(settings_dict.keys())
        found = set()
        if file or config.files.get("settings"):
            configparser = MyConfigParser(file or config.files["settings"])
            for k in sorted(configparser.keys()):
                matches = {
                    name
                    for name in settings_dict.keys()
                    if name.lower() in k.lower()
                }
                if matches:
                    found |= matches
                    click.secho(f"{k}={configparser[k]}")
        for name in settings_dict.keys():
            if name not in found:
                click.secho(f"{name}: nicht gesetzt", fg="yellow")
    elif mode == "write":
        for key, value in settings_dict.items():
            update_setting(
                config, key, value, null=value is None, setting_file=file
            )
            click.secho(f"{key}={value}", fg="green")
        if not no_reload:
            ctx.invoke(do_reload)
    else:
        raise NotImplementedError(mode)


@composer.command(
    help="Read or patch a service definition in docker-compose.yml."
)
@pass_config
@click.pass_context
@click.argument("name", required=True, shell_complete=_shell_complete_services)
@click.argument("value", required=False, default="")
@click.option("--file", required=False, default="")
@click.option("-R", "--no-reload", is_flag=True)
def docker_service(ctx, config, name, value, no_reload, file):
    pass

    if not value and not file:
        content = _parse_yaml(__read_file(config.files["docker_compose"]))
        service = content.get("services", {}).get(name)
        click.secho(json.dumps(service, indent=4), fg="green")
        return
    if file:
        value = __read_file(file)
    value = _parse_yaml(value)
    update_docker_service(config, name, value)
    if not no_reload:
        ctx.invoke(do_reload)


@composer.command(
    help="Show all effective settings (merged from all settings files)."
)
@pass_config
@click.pass_context
def show_effective_settings(ctx, config):
    from .myconfigparser import MyConfigParser

    config = MyConfigParser(config.files["settings"])
    for k in sorted(config.keys()):
        click.echo(f"{k}={config[k]}")


@composer.command(
    help="Configure queuejob channel worker counts. Without args shows current config."
)
@click.argument("name", required=False)
@click.argument("amount", required=False, type=int)
@pass_config
@click.pass_context
def queuejob_channels(ctx, config, name, amount):
    if name and amount is None:
        abort(f"Please define the amount of workers in {name}")

    from .myconfigparser import MyConfigParser

    file = config.files["queuejob_channels_file"]
    if not file.exists():
        myconfig = MyConfigParser(config.files["settings"])
        content = myconfig.get("ODOO_QUEUEJOBS_CHANNELS", "root:1")
        file.write_text(content)
    content = file.read_text()

    channels = content.split(",")

    if name:
        channels = list(
            filter(lambda x: x.strip().split(":")[0] != name, channels)
        )
        channels.append(f"{name}:{amount}")
        file.write_text(",".join(channels))
        click.secho("Now restart the queuejob container", fg="yellow")
    for channel in channels:
        click.secho(f"{channel}", fg="green")


def before_reload(config):
    customs_dir = Path(".")
    file = customs_dir / "devscripts" / "before_reload.py"
    if not file.exists():
        return
    subprocess.check_call(["python3", file])


def get_docker_host_ip():
    try:
        result = subprocess.run(
            [
                "docker",
                "network",
                "inspect",
                "bridge",
                "--format",
                "{{(index .IPAM.Config 0).Gateway}}",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        gateway_ip = result.stdout.strip()
        click.secho(f"Docker host IP (bridge gateway): {gateway_ip}")
        return gateway_ip
    except subprocess.CalledProcessError as e:
        click.secho("Failed to inspect Docker network:")
        abort(str(e))


def get_host_info():
    hostname = socket.gethostname()
    fqdn = socket.getfqdn()
    try:
        local_ip = socket.gethostbyname(hostname)
    except socket.gaierror:
        local_ip = "Unknown"

    return hostname, fqdn, local_ip


def _install_zebroo_extension():
    """Install the Zebroo VSCode extension if 'code' CLI is available."""
    code_bin = shutil.which("code") or shutil.which("code-insiders")
    if not code_bin:
        return
    vsix_url = "https://github.com/Odoo-Ninjas/vscodeextension_browserodoo/releases/latest/download/zebroo.vsix"
    vsix_path = Path(os.environ.get("HOME", "~")) / ".odoo" / "zebroo.vsix"
    try:
        subprocess.run(
            ["curl", "-fsSL", "-o", str(vsix_path), vsix_url],
            check=True,
            timeout=30,
        )
        subprocess.run(
            [
                code_bin,
                "--uninstall-extension",
                "MarcWimmerITE.odoobrowserITE",
            ],
            timeout=30,
            capture_output=True,
        )
        subprocess.run(
            [code_bin, "--install-extension", str(vsix_path), "--force"],
            check=True,
            timeout=30,
        )
        click.secho("Zebroo VSCode extension installed.", fg="green")
    except Exception as ex:
        click.secho(f"Could not install Zebroo extension: {ex}", fg="yellow")


def final_notes(config):
    click.secho(
        "\nTo apply the new settings to the containers run "
        "'odoo up -d' at least once.\n",
        fg="yellow",
        bold=True,
    )


def _setup_claude_settings(config):
    """Create .claude/settings.json with default permissions if DEVMODE is active."""
    if not config.DEVMODE:
        return
    claude_dir = Path(config.customs_dir) / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    settings_file = claude_dir / "settings.json"
    home = str(Path.home())
    odoo_dir = f"{home}/.odoo"
    default_allow = [
        "Bash(odoo *)",
        f"Edit({odoo_dir}/**)",
        f"Read({odoo_dir}/**)",
        "Bash(git log:*)",
        "Bash(git *)",
        "Bash(md5)",
        "Read(/tmp/**)",
        f"Bash(ls {odoo_dir}/settings*)",
    ]
    default_dirs = [
        "/tmp",
        f"{home}/.odoo",
    ]
    if settings_file.exists():
        settings = json.loads(settings_file.read_text())
    else:
        settings = {}
    permissions = settings.setdefault("permissions", {})
    existing_allow = permissions.get("allow", [])
    for entry in default_allow:
        if entry not in existing_allow:
            existing_allow.append(entry)
    permissions["allow"] = existing_allow
    existing_dirs = permissions.get("additionalDirectories", [])
    for entry in default_dirs:
        if entry not in existing_dirs:
            existing_dirs.append(entry)
    permissions["additionalDirectories"] = existing_dirs
    _write_text_with_sudo_fallback(
        settings_file, json.dumps(settings, indent=2) + "\n"
    )
    click.secho(f"Created {settings_file}", fg="green")


def _write_text_with_sudo_fallback(path, text):
    """Write ``text`` to ``path``. On PermissionError (typical when the
    file was left behind by a container running as root), retry via
    ``sudo tee`` and ``sudo chown`` so subsequent writes can stay
    passwordless.

    Falls back silently to a click warning if sudo is also unusable —
    .vscode launch/settings files are dev-ergonomics, not load-bearing,
    so we never want them to abort the reload.
    """
    path = Path(path)
    try:
        path.write_text(text)
        return
    except PermissionError:
        pass

    if not shutil.which("sudo"):
        click.secho(
            f"Cannot write {path}: permission denied and sudo not available.",
            fg="yellow",
        )
        return

    try:
        subprocess.run(
            ["sudo", "-n", "tee", str(path)],
            input=text,
            text=True,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        uid = os.getuid()
        gid = os.getgid()
        subprocess.run(
            ["sudo", "-n", "chown", f"{uid}:{gid}", str(path)],
            check=False,
        )
        click.secho(f"Reclaimed root-owned {path} via sudo.", fg="yellow")
    except subprocess.CalledProcessError as ex:
        click.secho(
            f"Cannot write {path}: permission denied and sudo failed ({ex}).",
            fg="yellow",
        )


def setup_launch_json(config):
    parent_dir = Path(config.customs_dir) / ".vscode"
    parent_dir.mkdir(parents=True, exist_ok=True)
    launch_json = parent_dir / "launch.json"
    task_json = parent_dir / "tasks.json"
    if launch_json.exists():
        content = launch_json.read_text()
    else:
        content = '{"version": "0.2.0", "configurations": []}'
    if task_json.exists():
        content_task = task_json.read_text()
    else:
        content_task = '{"version": "0.2.0", "configurations": []}'
    try:
        content = load_json(content)
    except Exception:
        abort(f"File {launch_json} is corrupt.")
    content_task = load_json(content_task)
    template = current_dir / "config" / "launch_template.json"
    template = template.read_text()
    template = template.replace(
        "{ODOO_PYTHON_DEBUG_PORT}", (config.ODOO_PYTHON_DEBUG_PORT or "0")
    )
    # Debug shell ('zodoo-shell-docker') runs in its own one-off `docker
    # compose run` container and must publish debugpy on a port distinct from
    # the always-published odoo service debug port — use debug_port + 1.
    _dbg_port = int(config.ODOO_PYTHON_DEBUG_PORT or "0")
    template = template.replace(
        "{ODOO_PYTHON_DEBUG_PORT_SHELL}",
        str(_dbg_port + 1) if _dbg_port else "0",
    )
    template = json.loads(template)

    if config.run_postgres:
        db_host = "127.0.0.1"
        db_port = config.HOST_DB_PORT
    else:
        db_host = config.DB_HOST
        db_port = config.DB_PORT

    manifest = MANIFEST()
    addons_path = ",".join(
        map(lambda x: f"${{workspaceFolder}}/{x}", manifest["addons_paths"])
    )
    HOME = os.getenv("HOME")
    server_wide_modules = (
        ",".join(manifest.get("server_wide_modules", [])) or "web"
    )
    from .myconfigparser import MyConfigParser  # NOQA

    myconfig = MyConfigParser(config.files["settings"])

    for debugconfig in template["configurations"]:
        args = {
            "--database": config.dbname,
            "--db_host": db_host,
            "--db_port": db_port,
            "--db_user": config.DB_USER,
            "--db_password": config.DB_PWD,
            "--addons-path": addons_path,
            "--workers": 0,
            "--max-cron-threads": 0,
            "--data-dir": f"{HOME}/.odoo/files",
            "--load": server_wide_modules,
        }
        lines = debugconfig.get("args", [])
        if lines:
            debugconfig["args"] = []
            for line in lines:
                for k in myconfig.keys():
                    line = line.replace(f"{{{k}}}", myconfig.get(k))
                debugconfig["args"].append(line)
            for k, v in args.items():
                lines = [
                    x for x in debugconfig["args"] if not x.startswith(k + "=")
                ]
                lines.append(f"{k}={v}")
                debugconfig["args"] = lines
        debugconfig["python"] = str(config.dirs["pyenv"] / "bin/python3")
        serverReadyAction = debugconfig.get("serverReadyAction")
        if serverReadyAction:
            serverReadyAction["uriFormat"] = serverReadyAction[
                "uriFormat"
            ].replace("xxxx", str(config.DEBUG_PORT))

    for taskconfig in template["tasks"]:
        cmd = taskconfig["command"]

        # Tasks that invoke the `odoo` CLI directly (e.g. the debug shell)
        # derive all config from the project dir. Prepending the launch-script
        # env vars here would override zodoo settings via env (env wins in the
        # settings precedence), e.g. a stale PROXY_PORT — so skip them.
        if cmd.lstrip().startswith("odoo "):
            continue

        def b(var):
            return "1" if var else "0"

        cmd = f"RUN_POSTGRES={b(config.run_postgres)} {cmd}"
        cmd = f"RUN_PROXY_PUBLISHED={b(config.run_proxy_published)} {cmd}"
        cmd = f"ON_OSX={b(on_osx())} {cmd}"
        cmd = f"ON_WINDOWS_WSL={b(on_windows_wsl())} {cmd}"
        cmd = f"PROJECTNAME={config.project_name} {cmd}"
        cmd = f"PORT={config.DEBUG_PORT} {cmd}"
        cmd = f"PROXY_PORT={config.DEBUG_PORT} {cmd}"
        cmd = f"DEVMODE={b(config.DEVMODE)} {cmd}"
        cmd = f"DEBUG_BROWSER={config.DEBUG_BROWSER} {cmd}"
        cmd = f"ODOO_PYTHON_DEBUG_PORT={config.ODOO_PYTHON_DEBUG_PORT} {cmd}"
        taskconfig["command"] = cmd

    template_config_names = [x["name"] for x in template["configurations"]]

    content["configurations"] = [
        x
        for x in content.get("configurations")
        if x.get("name") not in template_config_names
    ]
    content_task["tasks"] = [
        x
        for x in content_task.get("tasks", [])
        if x.get("label") not in [y["label"] for y in template["tasks"]]
    ]
    content["configurations"] += template["configurations"]
    content_task["tasks"] += template["tasks"]
    _write_text_with_sudo_fallback(launch_json, json.dumps(content, indent=4))
    _write_text_with_sudo_fallback(
        task_json, json.dumps(content_task, indent=4)
    )

    setup_vscode_settings(config)
    click.secho(f"VSCode launch.json updated at {launch_json}", fg="green")


def setup_vscode_settings(config):
    parent_dir = Path(config.customs_dir) / ".vscode"
    parent_dir.mkdir(parents=True, exist_ok=True)

    file = parent_dir / "settings.json"
    if file.exists():
        content = load_json(file.read_text())
    else:
        content = {}
    content["python.analysis.extraPaths"] = []
    manifest = MANIFEST()
    root = "${workspaceFolder}"
    content["python.analysis.extraPaths"].append(root)
    for path in manifest["addons_paths"]:
        content["python.analysis.extraPaths"].append(f"{root}/{path}")

    from .lib_setup import is_robot_env_installed

    robo_path = is_robot_env_installed(config)
    if "robotcode.python" not in content:
        if robo_path:
            content["robotcode.python"] = robo_path

    if not robo_path:
        click.secho(
            "Warning: please setup robot pyenv so that tests appear in your vscode: odoo setup-pyenv",
            fg="yellow",
        )
    _write_text_with_sudo_fallback(file, json.dumps(content, indent=4))


Commands.register(do_reload, "reload")
Commands.register(setting, "setting")
