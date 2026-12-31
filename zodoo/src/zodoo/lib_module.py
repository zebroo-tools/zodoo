import shutil
import time
import re
import sys
import arrow
import threading
import json
import subprocess
import inquirer
import traceback
from dataclasses import dataclass
from datetime import datetime
import shutil

import os
import tempfile
import click

from tqdm import tqdm
from copy import deepcopy
from .odoo_config import get_conn_autoclose

try:
    from gimera.repo import Repo
except ImportError:
    Repo = None
from .tools import __try_to_set_owner
from .tools import atomic_write_text
from .tools import _make_sure_module_is_installed
from .lib_command_log import logged_command
from .tools import get_hash
from .tools import get_directory_hash
from .tools import is_docker_available
from .tools import sync_folder
from .tools import __dcrun
from .tools import __cmd_interactive
from .tools import __get_installed_modules
from .cli import cli, pass_config, Commands
from .lib_clickhelpers import AliasedGroup
from .tools import _execute_sql
from .tools import get_services
from .tools import abort
from .tools import _update_setting
from .tools import _get_setting
from .tools import get_git_hash
from .tools import start_postgres_if_local
from .tools import _get_available_modules
from .tools import _get_available_unittests
from .tools import _is_in_container
from .module_tools import _determine_affected_modules_for_ir_field_and_related
from pathlib import Path
from functools import partial

DTF = "%Y-%m-%d %H:%M:%S"
KEY_SHA_REVISION = "sha.revision"


def get_all_modules_installed_by_manifest(config):
    from .module_tools import Modules

    manifest_modules = Modules().get_all_modules_installed_by_manifest()
    remove_some_modules(config, manifest_modules)
    return manifest_modules


def remove_some_modules(config, modules):
    from .odoo_config import MANIFEST

    devmode_uninstall = MANIFEST().get("devmode_uninstall", [])
    if config.devmode:
        for mod in devmode_uninstall:
            if mod in modules:
                modules.remove(mod)
            del mod


@dataclass
class _UpdateOpts:
    no_extra_addons_paths: bool
    non_interactive: bool
    no_install_server_wide_first: bool
    no_update_module_list: bool
    no_dangling_check: bool
    i18n: bool
    tests: bool
    test_tags: object
    default_test_tags: bool
    server_wide_modules: object
    log: object
    config_file: object
    recover_view_error: bool
    no_progress: bool
    no_restart: bool
    dry_run: bool
    stdout: object


def _display_modules(modules):
    def _get_module_name(x):
        if isinstance(x, str):
            return x
        return x.name

    modules = sorted(map(_get_module_name, modules))
    maxsize = max(len(x) for x in modules)
    lines = []
    for i in range(0, len(modules), 3):
        row = modules[i : i + 3]
        lines.append("".join(word.ljust(maxsize + 3) for word in row))
    for line in lines:
        print(line)


def _effective_test_tags(opts, module):
    if opts.default_test_tags:
        return ",".join(
            f"at_install/{x},post_install{x},standard/{x}" for x in module
        )
    else:
        return opts.test_tags or ""


def _build_update_params(modules, opts, manifest):
    from .module_tools import Module

    modules = list(
        map(
            lambda x: x.name if isinstance(x, Module) else x,
            modules,
        )
    )
    params = [",".join(modules)]
    if opts.no_extra_addons_paths:
        params += ["--no-extra-addons-paths"]
    if opts.non_interactive:
        params += ["--non-interactive"]
    if opts.no_install_server_wide_first:
        params += ["--no-install-server-wide-first"]
    if opts.no_update_module_list:
        params += ["--no-update-modulelist"]
    if opts.no_dangling_check:
        params += ["--no-dangling-check"]
    if opts.i18n:
        params += ["--i18n"]
    if not opts.tests:
        params += ["--no-tests"]
    tags = _effective_test_tags(opts, modules)
    if tags:
        params += ["--test-tags=" + tags]
    if opts.server_wide_modules:
        params += [
            "--server-wide-modules",
            opts.server_wide_modules,
        ]
    if manifest.get("upgrade_path", []):
        params += [
            "--upgrade-path",
            ",".join(manifest["upgrade_path"]),
        ]
    if opts.log:
        params += [f"--log={opts.log}"]
    params += ["--config-file=" + opts.config_file]
    return params


def _technically_update(
    modules,
    config,
    ctx,
    opts,
    manifest,
    update_log_file,
    module,
):
    if opts.dry_run:
        click.secho("Would update now modules: ")
        _display_modules(modules)
        return
    if not opts.no_progress:
        progress = ProgressBarDaemon(interval=0.2)
        progress.start()
    output = []

    def _eval_progress(line):
        def extract_progress(text):
            """Extracts module name and progress values from text like 'Loading module documents_project (192/510)'."""
            match = re.search(r"Loading module ([\w_]+) \((\d+)/(\d+)\)", text)
            if match:
                module_name, current, total = match.groups()
                return module_name, int(current), int(total)
            return None, None, None

        mod, prog, total = extract_progress(line)
        if total:
            prog = int(prog)
            total = int(total)
            progress.update_progress(mod, prog, total)
        output.append(line)

    try:
        params = _build_update_params(modules, opts, manifest)
        rc = list(
            _exec_update(
                config,
                params,
                non_interactive=not opts.no_progress,
                write_to_console=(
                    _eval_progress if not opts.no_progress else None
                ),
            )
        )
        if len(rc) == 1:
            rc = rc[0]
        else:
            rc, output = rc

        if opts.stdout:
            Path(opts.stdout).write_text(output)

        if not opts.no_progress:
            update_log_file.write_text("".join(output))

        if rc:
            if not opts.no_progress:
                click.secho(update_log_file.read_text())
            if opts.recover_view_error:
                try:
                    _try_to_recover_view_error(config, output)
                except RepeatUpdate as ex:
                    _technically_update(
                        ex.affected_modules,
                        config,
                        ctx,
                        opts,
                        manifest,
                        update_log_file,
                        module,
                    )
                except Exception as ex:
                    raise UpdateException(module) from ex
                else:
                    raise Exception(f"Error at update - please check logs")
            else:
                raise UpdateException(module)

    except UpdateException:
        raise
    except RepeatUpdate:
        raise
    except Exception as ex:
        click.echo(traceback.format_exc())
        ctx.invoke(show_install_state, suppress_error=opts.no_dangling_check)
        raise Exception(
            "Error at /update_modules.py - " "aborting update process."
        ) from ex
    finally:
        if not opts.no_progress:
            progress.stop()


def _perform_install(
    module,
    config,
    ctx,
    opts,
    manifest,
    update_log_file,
    since_git_sha,
    manifest_mode,
    installed_modules,
    dangling_modules,
    no_outdated_modules,
    update_strategy,
    param_module,
):
    from .module_tools import DBModules

    # Default: incremental update via stored SHA in DB
    # --manifest: skip incremental, update all MANIFEST install modules
    # --since-git-sha: deprecated, kept for backwards compat
    # --installed-modules (-i): always update installed modules, skip SHA shortcut
    effective_sha = since_git_sha
    # Set when the incremental (SHA) mode had to fall back to MANIFEST mode.
    # The caller asked for "whatever is due", so nothing due is not an error.
    sha_fallback = False
    if (
        not manifest_mode
        and not module
        and not effective_sha
        and not installed_modules
    ):
        conn = config.get_odoo_conn()
        effective_sha = _get_setting(conn, KEY_SHA_REVISION)

    if effective_sha and module:
        raise Exception("Conflict: since-git-sha and modules")
    if effective_sha:
        # Proactively check for a usable git repo before invoking git diff.
        # Baked images strip .git via append_odoo_src; without it any git
        # subprocess will fail and the failure is unrelated to the SHA.
        cwd = Path(os.getcwd())
        if not (cwd / ".git").exists():
            click.secho(
                f"No .git in {cwd} — cannot diff against stored update SHA "
                f"{effective_sha}. Falling back to full MANIFEST update "
                "(typical for baked images).",
                fg="yellow",
            )
            effective_sha = None
            manifest_mode = True
            module = []
            sha_fallback = True
        else:
            try:
                module = _get_modules_since_git_sha(effective_sha)
            except subprocess.CalledProcessError as e:
                # Stored SHA is unreachable in the current git history
                # (rebase / squash / partial clone). Don't crash — fall
                # back to MANIFEST-mode update.
                click.secho(
                    f"git diff against stored update SHA {effective_sha} "
                    f"failed ({e}). Falling back to full MANIFEST update.",
                    fg="yellow",
                )
                effective_sha = None
                manifest_mode = True
                module = []
                sha_fallback = True

        # Even if no modules changed by SHA, check if all manifest modules
        # are actually installed (e.g. after db reset only base is installed)
        not_installed = (
            DBModules.check_if_all_modules_from_install_are_installed(
                check_func=None
            )
        )
        if not_installed:
            click.secho(
                f"Following modules from MANIFEST are not yet installed: "
                f"{' '.join(not_installed)}",
                fg="yellow",
            )
            module = list(set(module + not_installed))

        if not module and not manifest_mode:
            click.secho("No module update required - exiting.")
            return
    else:
        module = _parse_modules(module)

    if not module and not effective_sha:
        module = _get_default_modules_to_update(
            config, manifest.get("uninstall", [])
        )
        if not module and sha_fallback and not dangling_modules:
            # Baked image (no .git) of a project whose MANIFEST installs
            # nothing beyond base and has nothing outdated: the startup
            # update has nothing to do. Raising "no modules to update" here
            # made every pod start with UPDATE_ON_STARTUP=1 exit with 255.
            click.secho("No module update required - exiting.")
            return

    def _get_outdated_modules():
        from .module_tools import Modules, DBModules

        outdated = set(
            map(
                lambda x: x.name,
                _get_outdated_versioned_modules_of_deptree(module),
            )
        )
        mods = Modules()
        outdated.update(DBModules.get_outdated_installed_modules(mods))
        return list(outdated)

    if not opts.no_restart:
        if config.use_docker and is_docker_available():
            Commands.invoke(
                ctx, "kill", machines=get_services(config, "odoo_base")
            )
            if config.RUN_PROXY:
                Commands.invoke(
                    ctx,
                    "up",
                    machines=["proxy"],
                    daemon=True,
                    no_recreate=True,
                )
            if config.run_redis:
                Commands.invoke(
                    ctx,
                    "up",
                    machines=["redis"],
                    daemon=True,
                    no_recreate=True,
                )
            if config.run_postgres:
                Commands.invoke(
                    ctx,
                    "up",
                    machines=["postgres"],
                    daemon=True,
                    no_recreate=True,
                )
            Commands.invoke(ctx, "wait_for_container_postgres")

    if not opts.no_dangling_check:
        _do_dangling_check(ctx, config, dangling_modules, opts.non_interactive)
    if installed_modules:
        module += __get_installed_modules(config)
    if dangling_modules:
        module += [x[0] for x in DBModules.get_dangling_modules()]
    module = list(filter(bool, module))
    if not module:
        raise Exception("no modules to update")

    click.echo("Run module update")
    if (
        config.odoo_update_start_notification_touch_file_in_container
        and not opts.dry_run
    ):
        atomic_write_text(
            config.odoo_update_start_notification_touch_file_in_container,
            datetime.now().strftime(DTF),
        )

    if update_strategy == "odoo.sh":
        click.secho(
            "Using update strategy 'odoo.sh' - only outdated modules are updated.",
            fg="yellow",
            bold=True,
        )
    else:
        source = "MANIFEST['install']"
        txt = f"Using default update strategy - all modules are updated from {source}"
        if param_module:
            source = ",".join(param_module)
            txt = f"Updating only modules and dependencies: {source}"
        click.secho(txt, fg="yellow", bold=True)

    trycount = 0
    max_try_count = 5
    while True:
        trycount += 1
        try:
            if not no_outdated_modules:
                outdated_modules = _get_outdated_modules()
                if outdated_modules:
                    click.secho(
                        f"Outdated modules: {','.join(outdated_modules)}",
                        fg="yellow",
                    )
                    _technically_update(
                        outdated_modules,
                        config,
                        ctx,
                        opts,
                        manifest,
                        update_log_file,
                        module,
                    )
            if update_strategy not in ["odoo.sh"]:
                _technically_update(
                    module,
                    config,
                    ctx,
                    opts,
                    manifest,
                    update_log_file,
                    module,
                )
        except RepeatUpdate:
            click.secho("Retrying update.")
            if trycount >= max_try_count:
                raise
        else:
            break

    if not opts.no_restart and config.use_docker and not _is_in_container():
        Commands.invoke(ctx, "restart", machines=["odoo"], no_recreate=True)
        # v14+ runs cronjobs/queuejobs as supervisor roles *inside* the odoo
        # container, so the restart above already restarted them. Poking the
        # legacy machine names here would go through the supervisor control
        # socket and, for a role whose gate is off (no `queue_job` module),
        # ask for a role that immediately exits again. Only the
        # pre-supervisor layouts (v11/v13) have real sibling containers.
        #
        # The two settings below are also the reason this block was dead
        # code: `run_odoocronjobs` and `run_queuejobs` are not settings we
        # ship — the real names are RUN_ODOO_CRONJOBS / RUN_ODOO_QUEUEJOBS.
        from .lib_control_with_docker import _has_in_container_supervisor

        if not _has_in_container_supervisor(config):
            if config.run_odoo_cronjobs:
                Commands.invoke(
                    ctx,
                    "restart",
                    machines=["odoo_cronjobs"],
                    no_recreate=True,
                )
            if config.run_odoo_queuejobs:
                Commands.invoke(
                    ctx,
                    "restart",
                    machines=["odoo_queuejobs"],
                    no_recreate=True,
                )
        Commands.invoke(ctx, "up", daemon=True, no_recreate=True)

    Commands.invoke(ctx, "status")
    if config.odoo_update_start_notification_touch_file_in_container:
        atomic_write_text(
            config.odoo_update_start_notification_touch_file_in_container,
            "0",
        )


class UpdateException(Exception):
    pass


class RepeatUpdate(Exception):
    def __init__(self, affected_modules):
        super().__init__(str(affected_modules))
        self.affected_modules = affected_modules


@cli.group(cls=AliasedGroup)
@pass_config
def odoo_module(config):
    pass


@odoo_module.command(name="abort-upgrade")
@pass_config
def abort_upgrade(config):
    click.echo("Aborting upgrade...")
    from .module_tools import DBModules

    DBModules.abort_upgrade()


def _get_default_modules_to_update(config, going_to_uninstall_modules):
    from .module_tools import Modules, DBModules

    mods = Modules()
    module = mods.get_customs_modules("to_update")
    uninstalled_modules = list(
        DBModules.get_uninstalled_modules_where_others_depend_on(
            going_to_uninstall_modules
        )
    )
    module += uninstalled_modules
    outdated_modules = list(DBModules.get_outdated_installed_modules(mods))
    module += outdated_modules
    remove_some_modules(config, module)

    return module


@odoo_module.command(name="update-module-file")
@click.argument(
    "module", nargs=-1, required=True, shell_complete=_get_available_modules
)
def update_module_file(module):
    from .module_tools import Module

    for module in module:
        Module.get_by_name(module, nocache=True).update_module_file()


def _filter_matches(the_filter, string, regex):
    if regex:
        return bool(re.search(the_filter, string))
    return the_filter in string


def _collect_test_files(
    tests, filter_module, name_filter, exclude_filter, regex
):
    from .module_tools import Module

    all_testfiles = []
    for module in tests:
        if filter_module and module not in filter_module:
            continue
        module = Module.get_by_name(module)
        testfiles = list(module.get_all_files_of_module())
        testfiles = [x for x in testfiles if str(x).startswith("tests/")]
        testfiles = [x for x in testfiles if str(x).endswith(".py")]
        testfiles = [x for x in testfiles if x.name != "__init__.py"]
        testfiles = [x for x in testfiles if x.name.startswith("test_")]

        for file in testfiles:
            test = module.name + "/" + str(file)
            if name_filter:
                if not _filter_matches(name_filter, test, regex):
                    continue
            ignore_file = False
            for exclude in exclude_filter:
                if _filter_matches(exclude, test, regex):
                    ignore_file = True
            if ignore_file:
                continue

            file = module.path / file
            all_testfiles.append(file)
    return all_testfiles


def _run_single_test(config, file, linecount):
    params = ["odoo", "/odoolib/unit_test.py", file]
    print("\033[1K\r", end="")
    click.secho(f"Running test: {file} [{linecount}]", fg="yellow", bold=True)
    res = __dcrun(
        config,
        params + ["--log-level=error", "--not-interactive"],
        returncode=True,
    )
    return res


def _execute_test_with_retry(
    config, file, linecount, no_db_reset, reset_db, success, failed
):
    import click_spinner

    sys.stdout.flush()
    with click_spinner.spinner(beep=True):
        res = _run_single_test(config, file, linecount)
    count_success_lines = 0
    was_success = None
    if res:
        if no_db_reset:
            failed.append(file)
            was_success = False
        else:
            click.secho(
                f"Test {file} failed on first attempt. Resetting db and trying once more.",
                fg="red",
            )
            reset_db()
            res = _run_single_test(config, file, linecount)
            if res:
                failed.append(file)
                click.secho(
                    f"Failed, running again with debug on: {file}",
                    fg="red",
                    bold=True,
                )
                __cmd_interactive(
                    config,
                    *(
                        [
                            "run",
                            "--rm",
                            "odoo",
                            "/odoolib/unit_test.py",
                            file,
                            "--log-level=debug",
                        ]
                    ),
                )
            else:
                success.append(file)
                was_success = True
                count_success_lines = linecount
    else:
        success.append(file)
        count_success_lines = linecount
        was_success = True
    return was_success, count_success_lines


@odoo_module.command(name="run-tests")
@pass_config
@click.pass_context
@click.argument(
    "module", nargs=-1, required=False, shell_complete=_get_available_modules
)
@click.option("-f", "--filter", help="Filter test names (simple wildcard)")
@click.option(
    "-F",
    "--exclude-filter",
    help="Filter test names (simple wildcard)",
    multiple=True,
)
@click.option("--regex", is_flag=True, help="Filter is regex")
@click.option(
    "-R",
    "--no-db-reset",
    is_flag=True,
    help="No database reset - uses current database",
)
def run_tests(ctx, config, module, filter, no_db_reset, regex, exclude_filter):
    start_postgres_if_local(ctx, config)
    started = datetime.now()
    if not config.devmode and not config.force:
        click.secho(
            "Devmode required to run unit tests. Database will be destroyed.",
            fg="red",
        )
        sys.exit(-1)

    if not config.force and not no_db_reset:
        click.secho(
            (
                "Please provide parameter -f - database will be dropped. Otherwise "
                "tests are run against existing db. \n\nodoo -f run-tests"
            ),
            fg="yellow",
        )

    from .odoo_config import MANIFEST

    tests = MANIFEST().get("tests", [])
    if not tests:
        click.secho("No test files found!")
        return

    def reset_db():
        if not no_db_reset:
            Commands.invoke(
                ctx, "wait_for_container_postgres", missing_ok=True
            )
            Commands.invoke(ctx, "reset-db")
            Commands.invoke(
                ctx, "update", "", tests=False, no_dangling_check=True
            )

    reset_db()

    all_testfiles = _collect_test_files(
        tests, module, filter, exclude_filter, regex
    )
    count_all_tests = len(all_testfiles)

    success, failed = [], []
    all_ran_tests = []
    ran_tests = []
    count_lines = 0
    count_success_lines = 0
    success_ratio = 0
    success_line_ratio = 0
    remaining = 0

    def display_progress():
        click.secho(
            (
                f"Successful Files: {success_ratio}% - "
                f"Successful Lines: {success_line_ratio}% - "
                f"Time: {elapsed}s- "
                f"{len(ran_tests)} tested - "
                f"{remaining} remaining"
            ),
            fg="yellow",
        )

    for file in sorted(all_testfiles):
        linecount = len(file.read_text().splitlines())

        ran_tests.append(file)
        count_lines += linecount
        all_ran_tests.append(file)

        if not config.use_docker:
            raise NotImplementedError()

        was_success, added_success_lines = _execute_test_with_retry(
            config,
            file,
            linecount,
            no_db_reset,
            reset_db,
            success,
            failed,
        )
        count_success_lines += added_success_lines

        success_ratio = round(
            (float(len(success)) / float(len(all_ran_tests)) * 100.0), 1
        )
        success_line_ratio = round(
            float(count_success_lines) / float(count_lines) * 100.0, 1
        )
        elapsed = (datetime.now() - started).total_seconds()
        remaining = count_all_tests - len(ran_tests)
        size = shutil.get_terminal_size()
        print("\033[F", end="")
        print("\033[F", end="")
        color = "green" if was_success else "red"
        click.secho(f"{file} [{linecount}]".ljust(size.columns), fg=color)
        display_progress()

    elapsed = (datetime.now() - started).total_seconds()
    click.secho(f"Time: {elapsed} seconds", fg="yellow")

    # in force-mode shut down
    if config.force and not no_db_reset:
        for _ in range(3):
            try:
                Commands.invoke(ctx, "down", volumes=True)
            except Exception:
                time.sleep(3)

    # Summary
    for mod in success:
        click.secho(str(mod), fg="green")
    click.secho("Tests OK", fg="green")

    if failed:
        click.secho("Tests failed: ", fg="red")
        for testfile in failed:
            lines = len(testfile.read_text().splitlines())
            click.secho(f"{testfile}\t[Lines: {lines}]", fg="red")
        display_progress()
        sys.exit(-1)
    else:
        display_progress()


@odoo_module.command(name="download-openupgrade")
@pass_config
@click.option("--version", help="Destination Version", required=True)
@click.pass_context
def download_openupgrade(ctx, config, version):
    from .odoo_config import customs_dir

    with tempfile.TemporaryDirectory() as tmpdir:
        dir_openupgrade = Path(tmpdir)
        subprocess.check_call(
            [
                "git",
                "clone",
                "--depth",
                "1",
                "--branch",
                version,
                "https://github.com/OCA/OpenUpgrade",
                dir_openupgrade / "openupgrade",
            ]
        )

        if float(version) < 14.0:
            destination_path = "odoo"
        else:
            destination_path = "openupgrade"

        sync_folder(
            dir_openupgrade / "openupgrade",
            customs_dir() / destination_path,
            excludes=[".git"],
        )


def _get_outdated_versioned_modules_of_deptree(modules):
    """

    Gets dependency tree of modules and copmares version in manifest with
    version in database. If db is newer then update is required.

    This usually habens after an update of odoo core.

    """
    from .module_tools import Modules, DBModules, Module
    from .module_tools import NotInAddonsPath
    from .odoo_config import MANIFEST

    mods = Modules()
    cache_db_modules = {}

    for module in sorted(modules):
        if module == "base":
            continue

        try:
            mod = Module.get_by_name(module)
        except (KeyError, NotInAddonsPath):
            click.secho(
                f"Warning module not found: {module}",
                fg="yellow",
            )
            continue
        for dep in mods.get_module_flat_dependency_tree(mod):
            if dep.name not in cache_db_modules:
                cache_db_modules[dep.name] = DBModules.get_meta_data(dep.name)
            meta_info = cache_db_modules[dep.name]
            if not meta_info:
                continue
            version = meta_info["version"]
            if not version:
                continue
            version = version.replace("~", ".")
            # Strip non-numeric prefixes like "saas" (e.g. "saas~19.2.1.3")
            parts = version.split(".")
            while parts and not parts[0].isdigit():
                parts.pop(0)
            if not parts:
                continue
            version = tuple([int(x) for x in parts])
            new_version = Module.get_by_name(dep).manifest_dict.get("version")
            if not new_version:
                continue
            new_version = tuple([int(x) for x in new_version.split(".")])
            if len(new_version) == 2:
                # add odoo version in front
                odoo_version = str(MANIFEST()["version"]).split(".")
                assert (
                    len(odoo_version) == 2
                ), f"Version in manifest should be like 16.0 not '{odoo_version}' as it is in {MANIFEST().path}"
                new_version = tuple(
                    list(map(int, odoo_version)) + list(new_version)
                )
                del odoo_version

            if new_version > version:
                # seen: if version in manifest is 14.0.1.0 and installed in
                # 13.0 odoo then version becomes inside odoo: 13.0.14.0.10
                # so try to match including current version:
                odoo_version = list(
                    map(int, str(MANIFEST()["version"]).split("."))
                )
                new_version = tuple(odoo_version + list(new_version))
                if new_version != version:
                    yield dep


@odoo_module.command(name="UPDATE")
@click.option(
    "--no-dangling-check",
    default=False,
    is_flag=True,
    help="Not checking for dangling modules",
)
@click.option("--non-interactive", "-I", is_flag=True, help="Not interactive")
@click.option(
    "--recover-view-error",
    is_flag=True,
    help="Can happen if per update fields are removed and views still referencing this field.",
)
@click.option(
    "--i18n", default=False, is_flag=True, help="Overwrite Translations"
)
@pass_config
@click.pass_context
def update2(
    ctx, config, no_dangling_check, non_interactive, recover_view_error, i18n
):
    # update2 is now equivalent to regular update (since-git-sha is default)
    Commands.invoke(
        ctx,
        "update",
        no_outdated_modules=True,
        no_dangling_check=no_dangling_check,
        non_interactive=non_interactive,
        recover_view_error=recover_view_error,
        i18n=i18n,
    )


@odoo_module.command()
@click.argument(
    "module", nargs=-1, required=False, shell_complete=_get_available_modules
)
@pass_config
@click.pass_context
def make_sure_module_is_installed(ctx, config, module):
    from .module_tools import DBModules

    if not module:
        abort("Please provide some modules.")
    installed_modules = DBModules.get_all_installed_modules()
    for mod in module:
        if mod not in installed_modules:
            ctx.invoke(update, module=[mod])
        else:
            click.secho(f"Module '{mod}' already installed.", fg="green")


@odoo_module.command()
@click.argument(
    "module", nargs=-1, required=False, shell_complete=_get_available_modules
)
@click.option(
    "--installed-modules",
    "-i",
    default=False,
    is_flag=True,
    help="Updates only installed modules",
)
@click.option(
    "--dangling-modules",
    "-d",
    default=False,
    is_flag=True,
    help="Updates only dangling modules",
)
@click.option(
    "--no-update-module-list",
    "-n",
    default=False,
    is_flag=True,
    help="Does not install/update module list module",
)
@click.option("--non-interactive", "-I", is_flag=True, help="Not interactive")
@click.option(
    "--check-install-state",
    default=True,
    is_flag=True,
    help="Check for dangling modules afterwards",
)
@click.option(
    "--no-restart",
    default=False,
    is_flag=True,
    help="If set, no machines are restarted afterwards",
)
@click.option(
    "--no-dangling-check",
    default=False,
    is_flag=True,
    help="Not checking for dangling modules",
)
@click.option("--tests", default=False, is_flag=True, help="Runs tests")
@click.option(
    "--i18n", default=False, is_flag=True, help="Overwrite Translations"
)
@click.option("--no-install-server-wide-first", default=False, is_flag=True)
@click.option("--no-extra-addons-paths", is_flag=True)
@click.option(
    "-c",
    "--config-file",
    default="config_update",
    help="Specify config file to use, for example config_update",
)
@click.option("--server-wide-modules")
@click.option(
    "--uninstall",
    is_flag=True,
    help="Executes just uninstallation of modules.",
)
@click.option(
    "--test-tags",
    help="e.g. at_install/account_accountant,post_install/account_accountant",
)
@click.option(
    "-l",
    "--log",
    default="info",
    type=click.Choice(["test", "info", "debug", "error"]),
    help="display logs with given level",
)
@click.option(
    "-dt",
    "--default-test-tags",
    is_flag=True,
    help="Adds at_install/{module},post_install/{module},standard/{module}",
)
@click.option(
    "--recover-view-error",
    is_flag=True,
    help="Can happen if per update fields are removed and views still referencing this field.",
)
@click.option(
    "-O",
    "--no-outdated-modules",
    is_flag=True,
    help="dont check for outdated modules (for migrations suitable)",
)
@click.option(
    "--since-git-sha",
    "-G",
    default=None,
    is_flag=False,
    help="(deprecated, now default behavior) Extracts modules changed since stored git sha",
)
@click.option(
    "--manifest",
    "-M",
    is_flag=True,
    default=False,
    help="Update all modules from MANIFEST install list (skip incremental since-git-sha detection)",
)
@click.option(
    "--stdout",
    is_flag=False,
    help="directs stdout to given file",
)
@click.option(
    "--no-scripts",
    is_flag=True,
)
@click.option(
    "-P",
    "--no-progress",
    is_flag=True,
    help="No progress, but allows interactive debugging",
)
@click.option(
    "-N",
    "--dry-run",
    is_flag=True,
)
@pass_config
@click.pass_context
@logged_command("update")
def update(
    ctx,
    config,
    module,
    since_git_sha,
    manifest,
    dangling_modules,
    installed_modules,
    non_interactive,
    no_update_module_list,
    no_install_server_wide_first,
    no_extra_addons_paths,
    no_dangling_check=False,
    check_install_state=True,
    no_restart=True,
    i18n=False,
    tests=False,
    test_tags=False,
    default_test_tags=False,
    config_file=False,
    server_wide_modules=False,
    uninstall=False,
    log=False,
    recover_view_error=False,
    no_outdated_modules=False,
    stdout=False,
    no_scripts=False,
    no_progress=False,
    dry_run=False,
):
    """
    Just custom modules are updated, never the base modules (e.g. prohibits adding old stock-locations)
    Minimal downtime;

    To update all (custom) modules set "all" here

    Sample call migration 13.0 -> 14.0:
    OPTS="--no-dangling-check --config-file=config_migration --server-wide-modules=web,openupgrade_framework --additional-addons-paths=openupgrade"
    odoo update $OPTS base

    # Real world sample:
    odoo update $OPTS base
    odoo update $OPTS mail
    odoo psql --sql "delete from ir_ui_view where id in (1,2,3,4);"
    odoo update $OPTS web
    odoo update $OPTS sale_product_configurator
    odoo update $OPTS hr
    odoo update $OPTS stock


    """
    from .odoo_config import customs_dir

    updateinprogress = config.dirs["run"] / "proxy_exchange" / "odoo_update"
    updateinprogress.parent.mkdir(parents=True, exist_ok=True)
    if not config.DEVMODE and updateinprogress:
        # The proxy's nginx workers run as nobody and must read the flag.
        atomic_write_text(updateinprogress, "1", mode=0o644)
    safepoint_marker = None
    try:

        started = arrow.get()

        if float(config.odoo_version) < 14.0:
            no_progress = True

        param_module = module

        if recover_view_error and not non_interactive:
            abort(
                "Recover view error requires non interactive execution (stdout parse required)"
            )

        click.secho(
            "Started with parameters: \n"
            f"no_dangling_check: {no_dangling_check}\n"
            f"modules: {module}\n"
        )
        click.secho(
            r"""
  __  ____   __    __     _  _  ____  ____   __  ____  ____
 /  \(    \ /  \  /  \   / )( \(  _ \(    \ / _\(_  _)(  __)
(  O )) D ((  O )(  O )  ) \/ ( ) __/ ) D (/    \ )(   ) _)
 \__/(____/ \__/  \__/   \____/(__)  (____/\_/\_/(__) (____)
        """,
            fg="green",
        )
        from .odoo_config import MANIFEST
        from .odoo_config import customs_dir

        update_strategy = config.UPDATE_STRATEGY
        assert update_strategy in [
            False,
            None,
            "",
            "odoo.sh",
        ], f"Invalid update strategy: {update_strategy}"

        # An explicit module selection on the CLI overrules UPDATE_STRATEGY:
        # positional modules, -i / --installed-modules, -d / --dangling-modules,
        # or -M / --manifest all signal "user wants exactly this set, not the
        # odoo.sh outdated-only shortcut".
        if update_strategy and (
            param_module or installed_modules or dangling_modules or manifest
        ):
            click.secho(
                f"Ignoring update strategy '{update_strategy}' because an "
                "explicit module selection (positional / -i / -d / -M) was "
                "provided.",
                fg="yellow",
            )
            update_strategy = None

        if test_tags and default_test_tags:
            abort("Conflict: parameter test-tags and default-test-tags")

        if dry_run:
            no_restart = True

        update_log_file = customs_dir() / "update.log"
        _assure_update_log_ignored(customs_dir(), config.owner_uid)
        update_log_file.write_text("")
        if config.owner_uid:
            __try_to_set_owner(
                int(config.owner_uid),
                update_log_file,
                verbose=True,
            )
        manifest_mode = manifest
        all_modules = (
            not param_module
            or len(param_module) == 1
            and param_module[0] in ["all", "base", False, None, ""]
        )
        if is_docker_available() and not dry_run:
            start_postgres_if_local(ctx, config)
        # Ask about modules without source before anything is stopped or
        # updated, so a refusal leaves the instance as it was.
        approved_without_source = []
        if uninstall or all_modules:
            to_uninstall = list(MANIFEST().get("uninstall", []))
            if config.devmode:
                to_uninstall += MANIFEST().get("devmode_uninstall", [])
            approved_without_source = _confirm_uninstall_without_source(
                to_uninstall, MANIFEST(), non_interactive, dry_run=dry_run
            )
        if is_docker_available() and not dry_run:
            # Always stop web/queuejobs/cronjobs before updating: live
            # workers holding row locks (queue_job / cron) make DDL
            # migrations (ALTER TABLE …) hit lock_timeout. The previous
            # logic only stopped `web` via the odoo_base kill path, which
            # left queue/cron workers around to block pre-migrate ALTERs.
            from .lib_control_with_docker import stop_update_blocking_roles

            stop_update_blocking_roles(config)
            # Writers are stopped now and postgres is up: set a named
            # restore point so a failed update can be rewound (opt-in via
            # PGBR_GUARD_UPDATE=1 + RUN_PGBACKREST=1).
            from . import lib_pgbackrest

            if lib_pgbackrest.guard_update_enabled(config):
                safepoint_marker = lib_pgbackrest.create_update_safepoint(
                    config
                )
                if safepoint_marker:
                    # zCloud's autoupdate greps this exact line for the
                    # marker - keep its wording.
                    click.secho(
                        f"pgBackRest update safepoint set: {safepoint_marker}",
                        fg="green",
                    )
                    # Taken after the restore point (writers are down), so
                    # the mark never lacks a file the database refers to.
                    lib_pgbackrest.create_update_filestore_mark(
                        config, safepoint_marker
                    )
        manifest = MANIFEST()
        if manifest.get("before-odoo-update", []) and not no_scripts:
            if os.getenv("NO_BEFORE_ODOO_COMMAND") != "1":
                click.secho("Running before-odoo-update", fg="yellow")
                if dry_run:
                    click.secho(
                        f"Would run before-odoo-update commands: {manifest.get('before-odoo-update',[])}"
                    )
                else:
                    _exec_commands(
                        ctx, config, manifest.get("before-odoo-update", [])
                    )

        opts = _UpdateOpts(
            no_extra_addons_paths=no_extra_addons_paths,
            non_interactive=non_interactive,
            no_install_server_wide_first=no_install_server_wide_first,
            no_update_module_list=no_update_module_list,
            no_dangling_check=no_dangling_check,
            i18n=i18n,
            tests=tests,
            test_tags=test_tags,
            default_test_tags=default_test_tags,
            server_wide_modules=server_wide_modules,
            log=log,
            config_file=config_file,
            recover_view_error=recover_view_error,
            no_progress=no_progress,
            no_restart=no_restart,
            dry_run=dry_run,
            stdout=stdout,
        )

        if not uninstall:
            _perform_install(
                module,
                config,
                ctx,
                opts,
                manifest,
                update_log_file,
                since_git_sha,
                manifest_mode,
                installed_modules,
                dangling_modules,
                no_outdated_modules,
                update_strategy,
                param_module,
            )

        _uninstall_devmode_modules(
            ctx, config, manifest, dry_run, approved_without_source
        )

        if uninstall or all_modules:
            _uninstall_marked_modules(
                ctx,
                config,
                manifest.get("uninstall", []),
                no_restart,
                approved_without_source=approved_without_source,
            )

        # check danglings
        if not no_dangling_check and all_modules:
            ctx.invoke(show_install_state, suppress_error=False)

        if check_install_state:
            _do_check_install_state(
                ctx, config, module, all_modules, no_dangling_check
            )

        _set_sha(config)

        duration = (arrow.get() - started).total_seconds()
        date = arrow.get().strftime("%Y-%m-%d %H:%M:%S")

        if not no_restart:
            _execute_after_update_scripts(config)
            # Bring web/queuejobs/cronjobs back up — we forced them down
            # at the start of the update so DDL pre-migrations could
            # acquire ACCESS EXCLUSIVE locks without contention.
            if is_docker_available() and not dry_run:
                from .lib_control_with_docker import (
                    start_update_blocking_roles,
                )

                start_update_blocking_roles(config)

        # Host only: inside a container the build context is not available.
        if is_docker_available() and not dry_run and not _is_in_container():
            from .lib_offsite import build_missing_offsite_image

            build_missing_offsite_image(config)

        click.secho(
            f"Update done at {date} - duration {duration}s", fg="yellow"
        )
        if not dry_run:
            from . import lib_pgbackrest

            if lib_pgbackrest.guard_update_enabled(config):
                lib_pgbackrest.discard_update_filestore_marks(config)
        if not no_progress:
            click.secho("Update-log here: ./update.log")
    except Exception:
        if safepoint_marker:
            from . import lib_pgbackrest

            lib_pgbackrest.offer_safepoint_rollback(
                ctx, config, safepoint_marker, non_interactive
            )
        raise
    finally:
        atomic_write_text(updateinprogress, "0", mode=0o644)


def _assure_update_log_ignored(project_dir, owner_uid=None):
    """Keep update.log out of git before it is written for the first time.

    Older zodoo versions appended ``update.log`` only after a successful
    update, the project templates ship ``/update.log``; either one counts.
    """
    gitignore = Path(project_dir) / ".gitignore"
    if gitignore.exists():
        rules = [line.strip() for line in gitignore.read_text().splitlines()]
        if "update.log" in rules or "/update.log" in rules:
            return
    from .lib_command_log import assure_gitignore_rule

    assure_gitignore_rule(gitignore, "/update.log", owner_uid)


def _execute_after_update_scripts(config):
    for file in [
        "/etc/odoo/after-update.sh",
    ]:
        if Path(file).exists():
            subprocess.run([file], check=True)


def _exec_commands(ctx, config, commands):
    for command in commands:
        cmd = (
            [sys.executable, sys.argv[0]]
            + ["-p", config.project_name]
            + command
        )
        env = deepcopy(os.environ)
        env["NO_BEFORE_ODOO_COMMAND"] = "1"
        subprocess.run(cmd, check=True, env=env)


def _uninstall_devmode_modules(
    ctx, config, manifest, dry_run, approved_without_source=None
):
    if config.devmode and manifest.get("devmode_uninstall", []):
        for mod in manifest["devmode_uninstall"]:
            if dry_run:
                click.secho(f"Would uninstall: {mod}")
                continue
            _uninstall_marked_modules(
                ctx,
                config,
                manifest["devmode_uninstall"],
                False,
                approved_without_source=approved_without_source,
            )


def _set_sha(config):
    conn = config.get_odoo_conn()
    try:
        sha = get_git_hash()
    except Exception:
        pass
    else:
        _update_setting(conn, KEY_SHA_REVISION, sha)


def _try_to_recover_view_error(config, output):
    """
    If a field is removed it can be that views still reference it, so
    remove the item from the view.

    Field "product_not_show_ax_code" does not exist in model "res.company"

    Field "dummy1" does not exist in model "res.partner"

    View error context:
    {'file': '/opt/src/odoo/addons/module_respartner_dummyfield2/partnerview.xml',
    'line': 3,
    'name': 'res.partner form',
    'view': ir.ui.view(545,),
    'view.model': 'res.partner',
    'view.parent': ir.ui.view(128,),
    'xmlid': 'view_res_partner_form'}

    Caution: this view is just the one that updates; the conflicting view is not listed.
    Just a select statement is created by the other view.
    """
    if isinstance(output, str):
        lines = output.splitlines()
    else:
        lines = output
    assert isinstance(lines, list)

    for i, line in enumerate(lines):
        match = re.findall(
            'Field "([^"]*?)" does not exist in model "([^"]*?)"', line
        )
        if match:
            field, model = match[0]
            affected_modules = (
                _determine_affected_modules_for_ir_field_and_related(
                    config, field, model
                )
            )
            raise RepeatUpdate(affected_modules)


def show_dangling():
    from .module_tools import DBModules

    dangling = list(DBModules.get_dangling_modules())
    if dangling:
        click.echo("Displaying dangling modules:")
        for row in dangling:
            click.echo(f"{row[0]}: {row[1]}")
    return bool(dangling)


@cli.command(name="dangling-modules", help="Show dangling modules.")
@pass_config
def dangling_modules(config):
    show_dangling()


def _do_check_install_state(
    ctx, config, module, all_modules, no_dangling_check
):
    from .module_tools import DBModules

    if all_modules:
        ctx.invoke(
            show_install_state,
            suppress_error=no_dangling_check,
            missing_as_error=True,
        )
    else:
        missing = DBModules.check_if_all_modules_from_install_are_installed(
            partial(remove_some_modules, config)
        )
        problem_missing = set()
        for module in module:
            if module in missing:
                problem_missing.add(module)
        if problem_missing:
            for missing in sorted(problem_missing):
                click.secho(f"Missing: {missing}", fg="red")
            abort("Missing after installation")


def _do_dangling_check(ctx, config, dangling_modules, non_interactive):
    from .module_tools import DBModules

    if any(x[1] == "uninstallable" for x in DBModules.get_dangling_modules()):
        if non_interactive:
            abort(
                "Danling modules exist. Provide --no-dangling-check otherwise."
            )
        for x in DBModules.get_dangling_modules():
            click.echo("{}: {}".format(*x[:2]))
        if (
            non_interactive
            or input(
                "Uninstallable modules found - "
                "shall I set them to 'uninstalled'? [y/N]"
            ).lower()
            == "y"
        ):
            _execute_sql(
                config.get_odoo_conn(),
                (
                    "update ir_module_module set state = "
                    "'uninstalled' where state = 'uninstallable';"
                ),
            )
    if DBModules.get_dangling_modules() and not dangling_modules:
        if show_dangling() and not non_interactive:
            input("Abort old upgrade and continue? (Ctrl+c to break)")
            ctx.invoke(abort_upgrade)


def _parse_modules(modules):
    if isinstance(modules, (str, bytes)):
        modules = modules.split(",")
    modules = list(
        filter(lambda x: x, sum(map(lambda x: x.split(","), modules), []))
    )  # '1,2 3' --> ['1', '2', '3']
    return modules


@odoo_module.command()
@click.argument(
    "modules", nargs=-1, required=False, shell_complete=_get_available_modules
)
@click.option(
    "-R",
    "--no-restart",
    default=False,
    is_flag=True,
    help="If set, no machines are restarted afterwards",
)
@pass_config
@click.pass_context
def uninstall(ctx, config, modules, no_restart):
    modules = _parse_modules(modules)
    _uninstall_marked_modules(ctx, config, modules, no_restart=no_restart)


def _has_source(module):
    from .module_tools import Module
    from .module_tools import NotInAddonsPath

    try:
        Module.get_by_name(module)
    except (NotInAddonsPath, KeyError):
        return False
    return True


def _confirm_uninstall_without_source(
    modules, manifest, non_interactive, dry_run=False
):
    """Return the installed modules from ``modules`` that have no source and
    may be uninstalled anyway; abort if any of them is not approved.

    Uninstalling drops the module's tables, so a module whose code is only
    missing by accident (forgotten addons path, broken gimera checkout, wrong
    branch) must never be removed silently. Approval is either the MANIFEST
    key ``uninstall_without_source`` or typing the module name at the prompt.
    """
    from .module_tools import DBModules

    sourceless = [
        x
        for x in modules
        if DBModules.is_module_installed(x) and not _has_source(x)
    ]
    if not sourceless:
        return []

    approved_in_manifest = set(manifest.get("uninstall_without_source", []))
    approved, refused = [], []
    for module in sourceless:
        models, field_count = DBModules.get_data_footprint(module)
        click.secho(
            f"\nModule '{module}' is marked for uninstall, but its source "
            "code is not in any addons path.",
            fg="red",
            bold=True,
        )
        click.secho("Uninstalling it drops this data irrevocably:", fg="red")
        for model in models:
            click.secho(
                f"  - model {model} (table {model.replace('.', '_')})",
                fg="red",
            )
        if not models:
            click.secho("  - no own models", fg="red")
        click.secho(
            f"  - {field_count} field(s) defined by this module", fg="red"
        )
        blocking = [
            x
            for x in DBModules.get_installed_dependents(module)
            if x not in modules
        ]
        if blocking:
            refused.append(module)
            click.secho(
                "Still required by installed modules that stay installed: "
                f"{', '.join(blocking)}",
                fg="red",
            )
            continue
        if dry_run:
            click.secho(f"Would ask before uninstalling {module}")
            continue
        if module in approved_in_manifest:
            click.secho(
                "Approved by MANIFEST 'uninstall_without_source'.",
                fg="yellow",
            )
            approved.append(module)
            continue
        if non_interactive or not sys.stdin.isatty():
            refused.append(module)
            continue
        answer = click.prompt(
            f"If the code is only missing by mistake, abort now. "
            f"Type '{module}' to uninstall it anyway",
            default="",
            show_default=False,
        )
        if answer.strip() == module:
            approved.append(module)
        else:
            refused.append(module)

    if refused:
        abort(
            "Not uninstalling module(s) without source: "
            f"{', '.join(refused)}\n"
            "Check the addons paths / gimera checkout first. To uninstall "
            "them anyway, confirm at the prompt or list them in the MANIFEST "
            "under 'uninstall_without_source'."
        )
    return approved


def _check_uninstall_descendants(
    modules, manifest_modules, approved_without_source=()
):
    from .module_tools import Module
    from .module_tools import NotInAddonsPath

    effective_uninstall = []
    errors = []
    for module in modules:
        try:
            objmod = Module.get_by_name(module)
            for desc in objmod.descendants:
                if desc in manifest_modules:
                    if not Module.get_by_name(desc).manifest_dict.get(
                        "auto_install"
                    ):
                        errors.append(
                            f"{objmod.name} has {desc.name} as descendant "
                            "which is still in the install section"
                        )
        except (NotInAddonsPath, KeyError):
            # Without source the dependency check already ran against the
            # database in _confirm_uninstall_without_source.
            if module in approved_without_source:
                effective_uninstall.append(module)
        else:
            effective_uninstall.append(module)
    if errors:
        abort("\n".join(errors))
    return effective_uninstall


def _build_uninstall_cmd(effective_uninstall):
    module_comma = ",".join(
        map(lambda x: f"'{x}'", sorted(effective_uninstall))
    )
    if len(effective_uninstall) > 10:
        click.secho(
            f"Uninstalling {len(effective_uninstall)} modules", fg="red"
        )
    else:
        click.secho(f"Uninstall {module_comma}", fg="red")
    module_comma = f"[{module_comma}]"
    return f"""
modules = self.env['ir.module.module'].search([('state', 'in', ['to upgrade', 'to install', 'installed'])])
modules = modules.filtered(lambda x: x.name in {module_comma})
for module in modules:
    try:
        from pathlib import Path
        print("-----------------------------------------------------------")
        print("Uninstalling: " + module.name)
        print("-----------------------------------------------------------")
        module.module_uninstall()
        self.env.cr.commit()
    except Exception as ex:
        print("-----------------------------------------------------------")
        print("ERROR UNINSTALL " + module.name)
        print(ex)
        print("-----------------------------------------------------------")
        Path("/opt/src/uninstall.log").write_text(str(ex))
    finally:
        env.clear()
        env.cr.rollback()
            """


def _run_uninstall_with_recovery(config, cmd, customs_dir):
    from .lib_talk import _xmlids

    while True:
        logfile = customs_dir / "uninstall.log"
        logfile.exists() and logfile.unlink()
        from .lib_control_with_docker import shell as lib_shell

        lib_shell(config, cmd)
        if logfile.exists():
            log = logfile.read_text()
            click.secho(
                "Error during uninstall - check log for details:\n",
                fg="red",
            )
            if (
                "Record does not exist or has been deleted" in log
                and "ir.model.fields(" in log
            ):
                match = re.search(r"\d+", log)
                if match:
                    id = match.group(0)
                    click.secho(
                        f"Trying to recover by removing ir.model.fields with id {id}",
                        fg="yellow",
                    )
                    _xmlids(
                        config,
                        name=None,
                        module=None,
                        model="ir.model.fields",
                        resid=id,
                        delete=True,
                    )
                else:
                    raise Exception(log)
            else:
                raise Exception(log)
        else:
            break


def _uninstall_marked_modules(
    ctx,
    config,
    modules,
    no_restart=False,
    approved_without_source=None,
    non_interactive=False,
):
    """
    Checks for file "uninstall" in customs root and sets modules to uninstalled.

    approved_without_source: result of _confirm_uninstall_without_source when
    the caller already asked (odoo update asks before stopping services);
    None means ask here.
    """
    from .module_tools import DBModules
    from .odoo_config import customs_dir
    from .odoo_config import MANIFEST
    from .tools import _is_in_container

    assert not isinstance(modules, str)

    if not modules:
        return

    if float(config.odoo_version) < 11.0:
        return
    modules = [x for x in modules if DBModules.is_module_installed(x)]
    if not modules:
        return
    click.secho(f"Going to uninstall {','.join(modules)}", fg="red")

    if approved_without_source is None:
        approved_without_source = _confirm_uninstall_without_source(
            modules, MANIFEST(), non_interactive
        )
    manifest_modules = get_all_modules_installed_by_manifest(config)

    effective_uninstall = _check_uninstall_descendants(
        modules, manifest_modules, approved_without_source
    )
    cmd = ""
    if effective_uninstall:
        cmd = _build_uninstall_cmd(effective_uninstall)
        _run_uninstall_with_recovery(config, cmd, customs_dir())

    uninstalled = bool(effective_uninstall)

    if uninstalled and not no_restart:
        if not _is_in_container():
            Commands.invoke(ctx, "restart", machines=["odoo"])

    modules = [x for x in modules if DBModules.is_module_installed(x)]
    if modules:
        if cmd:
            click.secho(cmd, fg="yellow")
        abort(
            f"Failed to uninstall - it is still installed: {','.join(modules)}"
        )


@odoo_module.command(name="update-i18n", help="Just update translations")
@click.argument(
    "module", nargs=-1, required=False, shell_complete=_get_available_modules
)
@click.option(
    "--no-restart",
    default=False,
    is_flag=True,
    help="If set, no machines are restarted afterwards",
)
@pass_config
@click.pass_context
def update_i18n(ctx, config, module, no_restart):
    from .odoo_config import MANIFEST

    manifest = MANIFEST()
    if config.run_postgres:
        Commands.invoke(
            ctx, "up", machines=["postgres"], daemon=True, no_recreate=True
        )
    Commands.invoke(ctx, "wait_for_container_postgres")
    module = _parse_modules(module)

    if not module:
        module = _get_default_modules_to_update(
            config, manifest.get("uninstall", [])
        )

    try:
        params = [",".join(module)]
        params += ["--non-interactive"]
        params += ["--no-update-modulelist"]
        params += ["--no-dangling-check"]
        params += ["--only-i18n"]
        retcode = next(_exec_update(config, params, non_interactive=True))
        if retcode:
            raise Exception("Error at update i18n happened.")
    except Exception:
        click.echo(traceback.format_exc())
        ctx.invoke(show_install_state, suppress_error=True)
        raise Exception(
            "Error at /update_modules.py - aborting update process."
        )

    if not no_restart:
        Commands.invoke(ctx, "restart", machines=["odoo"])


@odoo_module.command(name="show-install-state")
@pass_config
def show_install_state(config, suppress_error=False, missing_as_error=False):
    from .module_tools import DBModules

    dangling = list(DBModules.get_dangling_modules())
    if dangling:
        click.echo("Displaying dangling modules:")
    for row in dangling:
        click.echo(f"{row[0]}: {row[1]}")

    # get modules, that are not installed:
    missing = DBModules.check_if_all_modules_from_install_are_installed(
        partial(remove_some_modules, config)
    )
    for missing_item in missing:
        click.secho((f"Module {missing_item} not installed!"), fg="red")

    if not suppress_error:
        if dangling or (missing_as_error and missing):
            abort(
                "Dangling modules detected - "
                " please fix installation problems and retry! \n"
                f"Dangling: {dangling}\n"
                f"Missing: {missing}\n"
            )


@odoo_module.command(name="show-addons-paths")
@pass_config
def show_addons_paths(config):
    from .odoo_config import get_odoo_addons_paths

    paths = get_odoo_addons_paths(
        additional_addons_paths=config.ADDITIONAL_ADDONS_PATHS.split(",")
    )
    for path in paths:
        click.echo(path)


@odoo_module.command(name="show-conflicting-modules")
@pass_config
def show_conflicting_modules(config):
    from .odoo_config import get_odoo_addons_paths

    get_odoo_addons_paths(
        additional_addons_paths=config.ADDITIONAL_ADDONS_PATHS.split(",")
    )


def _exec_update(
    config, params, non_interactive=False, stdout=False, write_to_console=True
):
    from .lib_standard_image import is_standard_image
    from .lib_standard_image import update as standard_update

    if is_standard_image(config):
        # Das offizielle Image hat kein /odoolib -- Module werden mit dem
        # mitgelieferten Odoo-CLI installiert/aktualisiert. params[0] ist
        # die komma-getrennte Modulliste, die restlichen Flags steuern nur
        # unser eigenes Update-Skript und haben dort kein Gegenstueck.
        modules = (params[0] if params else "").split(",")
        yield standard_update(config, modules, non_interactive)
        return

    if Path("/odoolib/update_modules.py").exists():
        # this indicates the odoo container
        ret = subprocess.run(
            [os.getenv("ZODOO_PYTHON")]
            + ["/odoolib/update_modules.py"]
            + params
        )
        yield ret.returncode
    else:
        # `odoo_update` used to be a dedicated compose service; after
        # consolidation all odoo roles share the single `odoo` image, so
        # updates run as a one-off `docker compose run --rm odoo ...`.
        params = ["odoo", "/odoolib/update_modules.py"] + params
        if not non_interactive:
            yield __cmd_interactive(
                config,
                *(
                    [
                        "run",
                        "--rm",
                    ]
                    + params
                ),
            )
        else:
            try:
                returncode, output = __dcrun(
                    config,
                    list(params),
                    returnproc=True,
                    interactive=False,
                    write_to_console=write_to_console,
                )
                yield returncode
                yield output
            except subprocess.CalledProcessError as ex:
                yield ex.returncode


def _get_unittests_from_module(module_name):
    from .module_tools import Module

    testfiles = []
    module = Module.get_by_name(module_name)
    for _file in module.path.glob("tests/test*.py"):
        testfiles.append(_file)
    return testfiles


def _get_unittests_from_modules(module_names):
    testfiles = []
    for module in module_names:
        testfiles += _get_unittests_from_module(module)
    return testfiles


def _get_all_unittest_files(config):
    modules = get_all_modules_installed_by_manifest(config)
    return _get_unittests_from_modules(modules)


@odoo_module.command()
@click.option(
    "-m",
    "--manifest",
    help="Evaluate 'tests' section in MANIFEST",
    is_flag=True,
)
@pass_config
def list_unit_test_files(config, manifest):
    from .odoo_config import MANIFEST

    files = _get_all_unittest_files(config)

    if manifest:
        tests = MANIFEST().get("tests", [])
        files = list(
            filter(lambda file: str(Path(file).parent.parent) in tests, files)
        )

    click.secho("!!!")
    for file in files:
        click.secho(file)
    click.secho("!!!")


@odoo_module.command()
@pass_config
def list_robot_test_files(config):
    from .robo_helpers import _get_run_all_robottest_files

    files = _get_run_all_robottest_files()
    click.secho("!!!")
    for file in files:
        click.secho(file)
    click.secho("!!!")


def _resolve_unittest_files(config, file):
    from .odoo_config import customs_dir
    from .module_tools import Module

    if file and "/" not in file:
        try:
            module = Module.get_by_name(file)
            os.chdir(customs_dir())
        except Exception:
            pass
        else:
            tests = module.path.glob("tests/test*.py")
            file = ",".join(map(lambda x: str(x), tests))

    if file:
        return file.split(",")

    testfiles = list(sorted(_get_all_unittest_files(config)))
    message = "Please choose the unittest to run."
    filename = inquirer.prompt(
        [inquirer.List("filename", message, choices=testfiles)]
    ).get("filename")
    return [filename] if filename else []


def _build_unittest_params(
    todo, remote_debug, wait_for_remote, non_interactive, no_debug, log
):
    interactive = True
    params = [
        "odoo",
        "/odoolib/unit_test.py",
        f'{",".join(map(str, todo))}',
    ]
    if wait_for_remote:
        remote_debug = True
        interactive = False
    if non_interactive:
        interactive = False
    if no_debug:
        interactive = False

    if remote_debug:
        params += ["--remote-debug"]
    if wait_for_remote:
        params += ["--wait-for-remote"]
    if not interactive:
        params += ["--not-interactive"]

    results_filename = next(tempfile._get_candidate_names())
    params += ["--resultsfile", f"/opt/out_dir/{results_filename}"]
    if log:
        params += ["--log-level=debug"]
    else:
        params += ["--log-level=info"]
    return params, interactive, results_filename


def _display_test_results(test_result, output_json):
    passed = [x for x in test_result if not x["rc"]]
    errors = [x for x in test_result if x["rc"]]
    if output_json:
        click.secho("---")
        click.secho(json.dumps(test_result, indent=4))
    else:
        from tabulate import tabulate

        if passed:
            click.secho(
                tabulate(passed, headers="keys", tablefmt="fancy_grid"),
                fg="green",
            )
        if errors:
            click.secho(
                tabulate(errors, headers="keys", tablefmt="fancy_grid"),
                fg="red",
            )
    if errors:
        sys.exit(-1)


@odoo_module.command()
@click.argument(
    "file", required=False, shell_complete=_get_available_unittests
)
@click.option("-w", "--wait-for-remote", is_flag=True)
@click.option("-r", "--remote-debug", is_flag=True)
@click.option("-n", "--non-interactive", is_flag=True)
@click.option("-t", "--tags", is_flag=True)
@click.option("--output-json", is_flag=True)
@click.option("--log", is_flag=True)
@click.option(
    "--no-debug", is_flag=True, help="Disable interactive debugging (pudb)"
)
@pass_config
def unittest(
    config,
    file,
    remote_debug,
    wait_for_remote,
    non_interactive,
    output_json,
    tags,
    log,
    no_debug,
):
    """
    Collects unittest files and offers to run
    """
    todo = _resolve_unittest_files(config, file)
    if not todo:
        return

    for todoitem in todo:
        click.secho(str(todoitem), fg="blue", bold=True)

    params, interactive, results_filename = _build_unittest_params(
        todo,
        remote_debug,
        wait_for_remote,
        non_interactive,
        no_debug,
        log,
    )

    try:
        __dcrun(config, params, interactive=interactive)
    except subprocess.CalledProcessError:
        pass

    output_path = config.HOST_RUN_DIR / "odoo_outdir" / results_filename
    if not output_path.exists():
        abort("No testoutput generated - seems to be a technical problem.")
    test_result = json.loads(output_path.read_text())
    output_path.unlink()
    _display_test_results(test_result, output_json)


@odoo_module.command(help="For directly installed odoos.")
@pass_config
@click.pass_context
def generate_update_command(ctx, config):
    from .odoo_config import MANIFEST

    manifest = MANIFEST()
    modules = _get_default_modules_to_update(
        config, manifest.get("uninstall", [])
    )
    click.secho(f"-u {','.join(modules)}")


def _get_dirty_files(cwd):
    """Return files that are modified/added but not yet committed (dirty working tree)."""
    output = subprocess.check_output(
        ["git", "status", "--porcelain"],
        encoding="utf8",
        cwd=cwd,
    )
    files = []
    for line in output.strip().splitlines():
        if not line.strip():
            continue
        # porcelain format: XY filename (or XY old -> new for renames)
        parts = line[3:].split(" -> ")
        files.append(parts[-1])
    return files


def _get_changed_files(git_sha):
    from .tools import git_diff_files

    cwd = os.getcwd()
    filepaths = git_diff_files(cwd, git_sha, "HEAD")
    repo = Repo(cwd)

    # also include dirty (uncommitted) files
    dirty_files = _get_dirty_files(cwd)
    filepaths = list(set(filepaths + dirty_files))

    # check if there are submodules:
    filepaths2 = []
    cwd = Path(os.getcwd())
    # cache once - get_submodules() spawns `git submodule status`, which is
    # O(filepaths) expensive if called per iteration on big diffs.
    submodules_cache = list(repo.get_submodules())

    def get_submodule(filepath):
        for submodule in submodules_cache:
            try:
                filepath.relative_to(submodule.path)
                return submodule
            except ValueError:
                continue

    for filepath in filepaths:
        filepath = repo.path / filepath
        os.chdir(cwd)

        submodule = get_submodule(filepath)

        if submodule:
            current_commit = str(repo.hex)
            relpath = filepath.relative_to(repo.path)
            try:
                old_commit = subprocess.check_output(
                    [
                        "git",
                        "rev-parse",
                        f"{git_sha}:./{relpath}",
                    ],
                    encoding="utf8",
                ).strip()
            except subprocess.CalledProcessError:
                # submodule may not exist at old SHA (new submodule)
                filepaths2.append(str(relpath))
                continue
            new_commit = subprocess.check_output(
                ["git", "rev-parse", f"{current_commit}:./{relpath}"],
                encoding="utf8",
            ).strip()
            # now diff the submodule
            sub_changed = list(
                git_diff_files(filepath, old_commit, new_commit)
            )
            # also include dirty files from the submodule
            sub_dirty = _get_dirty_files(str(filepath))
            for filepath2 in set(sub_changed + sub_dirty):
                filepaths2.append(str(relpath / filepath2))
        else:
            filepaths2.append(str(filepath.relative_to(repo.path)))

    return filepaths2


@odoo_module.command(name="list-changed-modules")
@click.option("-s", "--start")
@click.pass_context
@pass_config
def list_changed_modules(ctx, config, start):
    modules = _get_changed_modules(start)

    click.secho("---")
    for module in modules:
        click.secho(module)


@odoo_module.command(name="list-changed-files")
@click.option("-s", "--start")
@click.pass_context
@pass_config
def list_changed_files(ctx, config, start):
    files = _get_changed_files(start)

    click.secho("---")
    for file in files:
        click.secho(file)


def _get_global_hash_paths(relative_to_customs_dir=False):
    from .odoo_config import customs_dir, MANIFEST

    manifest = MANIFEST()

    customs_dir_path = customs_dir()
    odoo_dir = manifest.odoo_dir
    odoo_path = customs_dir_path / odoo_dir
    global_hash_paths = [
        odoo_path / "odoo",
        odoo_path / "requirements.txt",
        odoo_path / "odoo-bin",
    ]
    if not relative_to_customs_dir:
        return global_hash_paths
    return [p.relative_to(customs_dir_path) for p in global_hash_paths]


hash_cache = {}


def _get_directory_hash(path):
    if path not in hash_cache:
        hash_cache[path] = get_directory_hash(path)
    return hash_cache[path]


@odoo_module.command()
@click.argument("module", required=True, shell_complete=_get_available_modules)
@click.option("-f", "--following", is_flag=True)
@click.option("-c", "--customs", is_flag=True)
@pass_config
@click.pass_context
def list_descendants(ctx, config, module, customs, following):
    from .module_tools import Module

    mod = Module.get_by_name(module)
    res = mod.descendants
    for mod in res:
        click.secho(f"descedant: {mod}", fg="green")


def _compute_module_hash(config, data):
    from .module_tools import Module
    from .module_tools import NotInAddonsPath

    paths = _get_global_hash_paths(True)
    for mod in data["modules"]:
        try:
            objmod = Module.get_by_name(mod)
            paths.append(objmod.path)
        except NotInAddonsPath:
            pass
    for mod in data["auto_install"]:
        paths.append(Module.get_by_name(mod).path)

    python_version = config.ODOO_PYTHON_VERSION
    to_hash = str(python_version) + ";"
    for path in list(sorted(set(paths))):
        _hash = _get_directory_hash(path)
        if _hash is None:
            raise Exception(
                f"No hash found for {path} try it again with --no-cache"
            )
        to_hash += f"{path} {_hash},"

    if config.verbose:
        todo = to_hash
        i = 0
        while todo:
            i += 1
            SIZE = 100
            part = todo[:SIZE]
            todo = todo[SIZE:]
            click.secho(f"{i}.\n{part}", fg="blue")
            click.secho(get_hash(part), fg="yellow")
        click.secho(f"\n\nTo Hash:\n{to_hash}\n\n")

    return get_hash(to_hash)


@odoo_module.command()
@click.argument("module", required=True, shell_complete=_get_available_modules)
@click.option("-N", "--no-cache", is_flag=True)
@click.option("-c", "--customs", is_flag=True)
@pass_config
@click.pass_context
def list_deps(ctx, config, module, no_cache, customs):
    import arrow

    started = arrow.get()
    from .module_tools import Modules, Module

    click.secho("Loading Modules...", fg="yellow")
    modules = Modules()
    if module == "all":
        do_all = True
        module = [Module.get_by_name(x) for x in modules.modules]
    else:
        do_all = False
        module = [Module.get_by_name(module)]

    result = {}
    for module in module:
        data = {"modules": []}
        data["modules"] = sorted(
            list(
                map(
                    lambda x: x.name,
                    modules.get_module_flat_dependency_tree(module),
                )
            )
            + [module.name]
        )

        data["auto_install"] = sorted(
            map(
                lambda x: x.name,
                modules.get_filtered_auto_install_modules_based_on_module_list(
                    data["modules"]
                ),
            )
        )
        part1 = arrow.get() - started
        started = arrow.get()
        if config.verbose:
            print(f"part1: {part1.total_seconds()}")

        data["hash"] = _compute_module_hash(config, data)
        part2 = arrow.get() - started
        if config.verbose:
            print(f"part2: {part2.total_seconds()}")

        if not do_all:
            result = data
        else:
            result[module.name] = data

    click.secho("---")
    if customs:
        result = _filter_customs(result)
    click.secho(json.dumps(result, indent=4))


def _filter_customs(modules):
    modules2 = {}
    from .module_tools import Module

    def _filter(module_name):
        mod = Module.get_by_name(module_name)
        return mod.is_customs

    for key in ["modules", "auto_install"]:
        modules[key] = list(filter(_filter, modules[key]))
    return modules


@odoo_module.command()
def migrate():
    click.secho(
        (
            "To migrate odoo 14.0 to 15.0 you would do:\n\n"
            "  * odoo download-openupgrade\n"
            "  * change gimera.yml to point to newer odoo version (and other modules)\n"
            "  * change version in MANIFEST to new version\n"
            "  * gimera purge\n"
            "  * gimera apply --update \n"
            "  * add 'openupgrade' to MANIFEST['addons-paths']\n"
            "  * add 'openupgrade_framework' to server-wide-modules\n"
            "  * add: MANIFEST['upgrade_path'] = ['/opt/src/openupgrade/openupgrade_scripts/scripts']\n"
            "  * odoo update config_migration\n"
            " \n"
            "  NOTE:  there is also an official odoo upgrade helper at: https://github.com/OCA/openupgrade\n"
            "  To install this official package: \n"
            "  1. gimera.yml:\n"
            "    - branch: master\n"
            "       path: upgrade-util\n"
            "       type: integrated\n"
            "       url: https://github.com/odoo/upgrade-util.git\n"
            "  2. MANIFEST:\n"
            '    - ["update_path"] = ["upgrade_util/src"]\n'
            "\n"
        ),
        fg="green",
    )


@odoo_module.command()
@click.option(
    "--skip-odoo",
    is_flag=True,
    help="Skip odoo modules (default: False)",
)
@click.option(
    "--skip-enterprise",
    is_flag=True,
    help="Skip enterprise modules (default: False)",
)
@click.option(
    "--skip-oca",
    is_flag=True,
    help="Skip OCA modules (default: False)",
)
@pass_config
@click.pass_context
def list_modules(ctx, config, skip_odoo, skip_enterprise, skip_oca):
    modules = list(sorted(get_all_modules_installed_by_manifest(config)))
    from .module_tools import Module
    from .odoo_config import MANIFEST

    m = MANIFEST()
    odoo_dir = m.get("odoo_dir", "odoo")

    def _filter(module):
        m = Module.get_by_name(module)
        if skip_odoo and str(m.path).startswith(odoo_dir + "/"):
            return False
        if skip_enterprise and str(m.path).startswith("enterprise/"):
            return False
        if skip_oca and "oca" in str(m.path).split("/")[0].lower():
            return False
        return True

    print("---")
    for m in [x for x in modules if _filter(x)]:
        print(m)


@odoo_module.command()
@pass_config
@click.pass_context
def list_outdated_modules(ctx, config):
    from .odoo_config import MANIFEST

    manifest = MANIFEST()
    modules = _get_default_modules_to_update(
        config, manifest.get("uninstall", [])
    )

    def _get_outdated_modules(module):
        return list(
            map(
                lambda x: x.name,
                set(_get_outdated_versioned_modules_of_deptree(module)),
            )
        )

    print("---")
    for mod2 in _get_outdated_modules(modules):
        print(mod2)


def _get_modules_since_git_sha(sha):
    from .odoo_config import MANIFEST

    module = list(_get_changed_modules(sha))

    # filter modules to defined ones in MANIFEST
    click.secho(f"Following modules change since last sha: {' '.join(module)}")

    module = list(filter(lambda x: x in MANIFEST()["install"], module))
    click.secho(
        "Following modules changed since last sha "
        f"(filtered to manifest): {' '.join(module)}"
    )
    return module


def _get_changed_modules(git_sha):
    from .module_tools import Module

    filepaths = _get_changed_files(git_sha)
    modules = []
    root = Path(os.getcwd())
    for filepath in filepaths:
        filepath = root / filepath

        try:
            module = Module(filepath)
        except Module.IsNot:
            pass
        else:
            modules.append(module.name)
    return list(sorted(set(modules)))


@odoo_module.command
@click.option("-f", "--fix-not-in-manifest", is_flag=True)
@click.option("--only-customs", is_flag=True)
@pass_config
def list_installed_modules(config, fix_not_in_manifest, only_customs):
    from .module_tools import DBModules, Module
    from .module_tools import NotInAddonsPath
    from .odoo_config import MANIFEST

    collected = []
    not_in_manifest = []
    manifest = MANIFEST()
    setinstall = manifest.get("install", [])

    for module in sorted(DBModules.get_all_installed_modules()):
        try:
            mod = Module.get_by_name(module)
        except (Module.IsNot, NotInAddonsPath, KeyError):
            click.secho(
                f"Ignoring {module} - not found in source", fg="yellow"
            )
            continue
        if only_customs:
            try:
                parts = mod.path.parts
            except Module.IsNot:
                click.secho(
                    f"Ignoring {module} - not found in source", fg="yellow"
                )
                continue
            if not mod.is_customs:
                continue
        try:
            click.secho(f"{module}: {mod.path}", fg="green")
            if not [x for x in setinstall if x == module]:
                not_in_manifest.append(module)
        except KeyError:
            collected.append(module)

    for module in not_in_manifest:
        if fix_not_in_manifest:
            setinstall += [module]
            click.secho(f"Added to manifest: {module}", fg="green")
        else:
            click.secho(f"Not in MANIFEST: {module}", fg="yellow")
    for module in collected:
        click.secho(f"Not in filesystem: {module}", fg="red")

    if fix_not_in_manifest:
        manifest["install"] = setinstall
        manifest.rewrite()


@odoo_module.command()
@click.argument("module", required=True, shell_complete=_get_available_modules)
@click.pass_context
@pass_config
def zip(config, ctx, module):
    from .module_tools import Module

    try:
        mod = Module.get_by_name(module)
        module_path = Path(os.getcwd()) / mod.path
    except Exception:
        module_path = Path(os.getcwd()) / module

    if not module_path.exists():
        abort(f"{module_path} not found.")

    zipfile = Path(os.getcwd()) / f"{module}.zip"
    if zipfile.exists():
        zipfile.unlink()
    subprocess.check_call(
        ["/usr/bin/zip", "-r", zipfile.name, "."], cwd=module_path
    )
    shutil.move(Path(module_path / zipfile.name), zipfile)
    click.secho(f"Created zipfile: {zipfile}", fg="green")


@odoo_module.command()
@click.argument("module", required=True, shell_complete=_get_available_modules)
@click.argument("repourl", required=True)
@click.option("--update", is_flag=True)
@click.pass_context
@pass_config
def download_module(config, ctx, module, repourl, update):
    _make_sure_module_is_installed(ctx, config, module, repourl, update)
    click.secho(f"Successfully downloaded and installed {module}", fg="green")


@odoo_module.command()
@click.pass_context
@pass_config
def scan_addons_paths(config, ctx):
    from .odoo_config import customs_dir

    res = set()
    root = customs_dir()
    for path in root.rglob("__manifest__.py"):
        res.add(path.parent.parent.relative_to(root))
    for item in sorted(res):
        click.secho(str(item))


class ProgressBarDaemon(threading.Thread):
    def __init__(self, interval=1.0):
        super().__init__(daemon=True)
        self.interval = interval
        self.running = True
        self.total = None
        self.pbar = tqdm(
            total=100,
            bar_format="\033[95m{l_bar}{bar}\033[0m {n_fmt}/{total_fmt} [{elapsed}<{remaining}]",
            dynamic_ncols=True,
        )
        self.pbar.set_description("Waiting for update process")

    def run(self):
        while self.running:
            self.pbar.refresh()
            time.sleep(self.interval)

    def get_total(self):
        return self.get_to_install_modules()

    def get_to_install_modules(self):
        with get_conn_autoclose() as cr:
            cr.execute(
                "select count(*) from ir_module_module where state in ('to install', 'to upgrade')"
            )
            record = cr.fetchone()
        return record[0]

    def update_progress(self, module, progress, total):
        self.pbar.total = total
        self.pbar.n = progress
        text = module.ljust(40)
        self.pbar.set_description(text)

    def write(self, line):
        if self.pbar:
            self.pbar.write(line)
        else:
            print(line)

    def stop(self):
        self.running = False
        if self.pbar:
            self.pbar.close()


Commands.register(update)
Commands.register(show_install_state)
Commands.register(uninstall)
Commands.register(dangling_modules)
