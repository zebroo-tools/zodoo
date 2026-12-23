"""The prebuild workflow must end up with every service it wants to build.

``.github/workflows/prebuild-images.yml`` switches services on with
``odoo setting`` and then builds a fixed list. The runners have DEVMODE=1, and
there the ``__after_settings.py`` hooks of some services switch them off again.
The service is then missing from the compose file and ``odoo build`` fails with
``could not find any target matching '<service>'`` - but only once its image
has to be built, so the mistake stays hidden for weeks. These tests apply the
settings from the workflow file to the real hooks and need no Docker.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from zodoo import lib_zodoo_registry

REPO_ROOT = Path(__file__).resolve().parents[4]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "prebuild-images.yml"

pytestmark = pytest.mark.skipif(
    not WORKFLOW.exists(), reason="workflow not part of this checkout"
)


def _steps():
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["prebuild"]["steps"]


def _step(name):
    return next(step for step in _steps() if step.get("name") == name)


def _build_script():
    return _step("Build, scan and push generic images")["run"]


def _workflow_settings():
    return dict(
        re.findall(
            r'^\s*odoo setting "(\w+)=([^"]*)"', _build_script(), re.MULTILINE
        )
    )


def _workflow_services():
    services = []
    for value in re.findall(
        r'^\s*SERVICES="([^"]*)"', _build_script(), re.MULTILINE
    ):
        services += [s for s in value.split() if not s.startswith("$")]
    return services


def _default_settings():
    settings = {}
    for path in sorted(REPO_ROOT.glob("*/default.settings")):
        settings.update(
            re.findall(r"^(\w+)=(.*)$", path.read_text(), re.MULTILINE)
        )
    return settings


def _run_switch(service):
    """RUN_* switch of a service: named after the directory it lives in."""
    directory = service
    if not (REPO_ROOT / service / "docker-compose.yml").exists():
        directory = lib_zodoo_registry._BUILD_CONTEXT_ALIASES[service]
    return f"RUN_{directory.upper()}"


def _hooks():
    return {
        path.parent.name: path
        for path in sorted(REPO_ROOT.glob("*/__after_settings.py"))
    }


# These two need a real project (MANIFEST, gimera.yml) and cannot run here.
HOOKS_NEEDING_A_PROJECT = {"odoo", "logcollector"}


def _run_all_after_settings(settings):
    config = SimpleNamespace(WORKING_DIR="/project")
    for name, path in _hooks().items():
        if name in HOOKS_NEEDING_A_PROJECT:
            continue
        spec = importlib.util.spec_from_file_location(f"{name}_hook", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.after_settings(settings, config=config)


def test_all_services_stay_enabled_on_devmode_runner(monkeypatch, tmp_path):
    """No hook may switch off a service that the workflow builds."""
    # The postgres hook looks for ~/.odoo/postgres.conf.
    monkeypatch.setenv("HOME", str(tmp_path))
    services = _workflow_services()
    assert {"pgbackrest", "offsite"} <= set(services)
    settings = {**_default_settings(), **_workflow_settings(), "DEVMODE": "1"}

    _run_all_after_settings(settings)

    switched_off = [s for s in services if settings[_run_switch(s)] != "1"]
    assert switched_off == []


@pytest.mark.parametrize("name", sorted(HOOKS_NEEDING_A_PROJECT))
def test_skipped_hooks_do_not_touch_run_switches(name):
    """Otherwise the test above would miss a service they switch off."""
    assert not re.search(
        r"""settings\[["']RUN_\w+["']\]\s*=[^=]""", _hooks()[name].read_text()
    )


def test_every_prebuilt_service_has_a_content_tag():
    """Without registry_tag.yml the tag needs a project's requirements.hash.

    The prebuild project has none: the image is built and scanned, then
    zodoo-push skips it with "Cannot compute tag".
    """
    services = _workflow_services()
    assert "odoo_metrics_exporter" in services
    without_tag = []
    for service in services:
        directory = lib_zodoo_registry._BUILD_CONTEXT_ALIASES.get(
            service, service
        )
        if not (REPO_ROOT / directory / "registry_tag.yml").exists():
            without_tag.append(service)
    assert without_tag == []


def test_report_upload_cannot_fail_the_run():
    """A full artifact quota must not turn a successful run red."""
    assert _step("Upload Trivy reports")["continue-on-error"] is True


def test_scan_still_blocks_the_push():
    build = _step("Build, scan and push generic images")
    assert "continue-on-error" not in build
    script = build["run"]
    assert script.startswith("set -euo pipefail")
    scan = script.index('trivy-scan-images.sh" scan')
    verify = script.index('trivy-scan-images.sh" verify')
    push = script.index("odoo zodoo-push $SERVICES")
    assert scan < verify < push
