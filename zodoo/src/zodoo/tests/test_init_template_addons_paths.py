"""The init templates list every active gimera folder in addons_paths.

gimera fetches the repos of gimera.yml (e.g. addons_OCA/queue), but Odoo
only finds their modules when the folder is in the MANIFEST addons_paths.
Without it, a module depending on queue_job stopped the setup with
"Module has no path: queue_job".
"""

import ast
from pathlib import Path

import pytest
import yaml

TEMPLATES = (
    Path(__file__).resolve().parents[4] / "templates" / "customs_template"
)
VERSIONS = sorted(
    p.name
    for p in TEMPLATES.iterdir()
    if (p / "MANIFEST").is_file() and (p / "gimera.yml").is_file()
)


def test_templates_found():
    assert "19.0" in VERSIONS


@pytest.mark.parametrize("version", VERSIONS)
def test_active_gimera_folders_are_addons_paths(version):
    manifest = ast.literal_eval((TEMPLATES / version / "MANIFEST").read_text())
    repos = yaml.safe_load((TEMPLATES / version / "gimera.yml").read_text())
    folders = [r["path"] for r in (repos or {}).get("repos") or []]
    # The Odoo source is listed by its addons subfolders, not by its root.
    missing = [
        f
        for f in folders
        if f != "odoo" and f not in manifest.get("addons_paths", [])
    ]
    assert (
        not missing
    ), "{}: gimera folders missing in addons_paths: {}".format(
        version,
        missing,
    )
