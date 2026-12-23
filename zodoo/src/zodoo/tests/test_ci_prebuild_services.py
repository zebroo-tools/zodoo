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


def _run_after_settings(service, settings):
    path = REPO_ROOT / service / "__after_settings.py"
    spec = importlib.util.spec_from_file_location(f"{service}_hook", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.after_settings(settings, config=None)


@pytest.mark.parametrize("service", ["pgbackrest", "offsite"])
def test_service_stays_enabled_on_devmode_runner(service):
    assert service in _workflow_services()
    settings = {"RUN_POSTGRES": "1", **_workflow_settings(), "DEVMODE": "1"}

    _run_after_settings(service, settings)

    assert settings[f"RUN_{service.upper()}"] == "1"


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
