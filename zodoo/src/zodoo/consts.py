# Part of Zebroo GmbH. See LICENSE file for full copyright and licensing details (www.zebroo.de/license).
from .tools import _search_path
import os
import subprocess

# Profiles a container can be *started* in. resolve_profiles("all") expands to
# this list, and up() iterates it — so anything listed here gets started.
DOCKER_PROFILES = ["manual", "auto"]

# Tool images: built, never run as a service.
#
# Deliberately NOT part of DOCKER_PROFILES. The rsync image is only in the
# compose file so that it gets built; it is used via `docker run
# <project>-rsync:latest ...` from the snapshot code. Left in the default
# "auto" profile, `odoo up -d` starts it, its entrypoint runs `rsync` without
# arguments, and it exits 1 — which the crash watchdog (7.2.0+) reads as a
# crash and restarts every minute on DEVMODE=0 hosts.
#
# Moving it to the existing "manual" profile would fix the start but stop the
# build, because `odoo build` runs with profile "auto" — and a missing
# <project>-rsync:latest only shows up when someone restores a snapshot.
# Hence a profile that the build includes and up does not.
BUILD_ONLY_PROFILE = "build_only"

# What `odoo build` has to cover: everything that runs, plus the tool images.
BUILD_PROFILES = ["auto", BUILD_ONLY_PROFILE]
VERSIONS = [
    7.0,
    8.0,
    9.0,
    10.0,
    11.0,
    12.0,
    13.0,
    14.0,
    15.0,
    16.0,
    17.0,
    18.0,
]
YAML_VERSION = "3.7"
DEFAULT_IMAGES_REPO = "https://github.com/zebroo-tools/zodoo"


def resolve_profiles(profile):
    if profile == "all":
        return DOCKER_PROFILES
    return profile.split(",")


default_dirs = {
    "admin": "admin",
    "odoo_home": "",
    "run": "${run}",
    "run.build.odoo": "${run}/build.odoo",
    "run/proxy": "${run}/proxy",
    "run/restore": "${run}/restore",
    "run/router": "${run}/router",
    "images/proxy": "images/proxy",
    "telegrambot": "config/telegrambat",
    "venv": "${run}/venv",
    "run_native_config_dir": "${run}/configs",
    "run_native_bin_dir": "${run}/bin",
    "run_native_requirements": "${run}/requirements",  # requirement files
    "run_native_out_dir": "${run}/odoo_outdir",
    "odoo_tools": "$odoo_home",
    "odoo_data_dir": os.getenv("odoo_data_dir")
    or os.getenv("ODOO_DATA_DIR")
    or "~/.odoo/files",
    "user_conf_dir": "~/.odoo",
    "delegator": "~/.odoo/delegator",
    "images": "~/.odoo/images",
    "pyenv": "~/.pyenv/versions/${project_name}",
}

default_files = {
    "queuejob_channels_file": "${run}/queue-job-channels.txt",
    "odoo_docker_file": "${run.build.odoo}/Dockerfile.odoo",
    "after_reload_script": "/usr/local/bin/after-odoo-reload.sh",
    "after_up_script": "/usr/local/bin/after-odoo-up.sh",
    "odoo_config_file_additions": "~/.odoo/odoo.config",
    "odoo_config_file_additions.project": "~/.odoo/odoo.config.${project_name}",
    "project_settings": "~/.odoo/settings.${project_name}",
    "project_docker_compose.home": "~/.odoo/docker-compose.yml",
    "project_docker_compose.home.project": "~/.odoo/docker-compose.${project_name}.yml",
    "project_docker_compose.local": "${working_dir}/.odoo/docker-compose.${project_name}.yml",
    "system_settings": "/etc/odoo/settings",
    "user_settings": "~/.odoo/settings",
    "docker_bin": _search_path("docker"),
    "docker_compose": "${run}/docker-compose.yml",
    "docker_compose_bin": None,
    "debugging_template_withports": "config/template_withports.yml",
    "debugging_template_onlyloop": "config/template_onlyloop.yml",
    "debugging_template_remote_debugging": "config/template_remote_debugging.yml",
    "debugging_composer": "${run}/debugging.yml",
    "settings": "${run}/settings",
    "odoo_instances": "${run}/odoo_instances",
    "config/default_network": "config/default_network",
    "config/cicd_network": "config/cicd_network_for_project.yml",
    "run/odoo_debug.txt": "${run}/debug/odoo_debug.txt",
    "run/snapshot_mappings.txt": "${run}/snapshot_mappings.txt",
    "images/proxy/instance.conf": "images/proxy/instance.conf",
    "commit": "odoo.commit",
    "native_bin_install_requirements": "${run_native_bin_dir}/install-requirements",
    "native_bin_restore_dump": "${run_native_bin_dir}/restore-db",
    "native_collected_requirements_from_modules": "${run_native_bin_dir}/customs-requirements.txt",
    "start-dev": "~/.odoo/start-dev",
    "delegator_registry": "${delegator}/registry.json",
    "pgcli_history": "${run}/pgcli_history",
    "build.settings": "${run}/build.settings",
    "project_msg": "~/.odoo/settings.${project_name}.msg.txt",
}


_docker_compose_bin_cache = None
_docker_compose_bin_resolved = False


def _resolve_docker_compose_bin():
    """Detect whether docker compose (v2) or docker-compose (v1) is available.

    Called lazily the first time a command actually needs Docker — not at
    import time — so the CLI stays usable inside containers where Docker
    is absent (e.g. ``odoo update`` inside a Kubernetes pod).

    Result is cached so the subprocess probe only runs once per process.
    """
    global _docker_compose_bin_cache, _docker_compose_bin_resolved
    if _docker_compose_bin_resolved:
        return _docker_compose_bin_cache
    _docker_compose_bin_resolved = True
    _docker_compose_bin_cache = _probe_docker_compose()
    return _docker_compose_bin_cache


def _probe_docker_compose():
    try:
        docker = _search_path("docker")
        if docker:
            r = subprocess.run([docker, "compose"], capture_output=True)
            if r.returncode == 0:
                return [docker, "compose"]
    except (FileNotFoundError, OSError):
        pass
    try:
        dc = _search_path("docker-compose")
        if dc:
            # Verify it actually runs (broken shebang → OSError at exec time)
            r = subprocess.run([dc, "version"], capture_output=True)
            if r.returncode == 0:
                return [dc]
    except (FileNotFoundError, OSError):
        pass
    return None


default_commands = {
    "dc": [
        "-p",
        "${project_name}",
        "-f",
        "${docker_compose}",
    ],
    "dc2": [
        "${docker_bin}",
        "compose",
        "-p",
        "${project_name}",
        "-f",
        "${docker_compose}",
    ],
}

FILE_DIRHASHES = ".dirhashes"


# Steps of `odoo handover` (zero-downtime web swap). Everything except "all"
# is a verb of the in-container supervisor (odoo/bin/supervisor.py,
# HANDOVER_VERBS / status); "all" maps to its "handover" verb.
HANDOVER_STEPS = (
    "all",
    "status",
    "standby",
    "scan-modules",
    "switch",
    "retire",
    "abort",
)
