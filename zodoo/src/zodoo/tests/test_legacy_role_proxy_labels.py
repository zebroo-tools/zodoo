"""Legacy roles cloned from the odoo service must not be proxy backends.

``_ensure_legacy_role`` deep-copies the odoo service for cronjobs, queuejobs
and update. The copy took the ``proxy_config*`` labels along, so the proxy
hook created a ``location /`` for every role and nginx refused to start with
"duplicate location".
"""

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]


def _after_compose():
    path = REPO_ROOT / "odoo" / "__after_compose.py"
    spec = importlib.util.spec_from_file_location("after_compose_hook", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_legacy_role_drops_proxy_labels():
    hook = _after_compose()
    services = {
        "odoo": {
            "image": "odoo",
            "labels": {
                "proxy_config": "location / {}",
                "proxy_config_chat": "location /websocket {}",
                "keep.me": "1",
            },
            "environment": {},
        }
    }
    hook._ensure_legacy_role(services, "odoo_cronjobs", env={})
    labels = services["odoo_cronjobs"]["labels"]
    assert not [k for k in labels if k.startswith("proxy_config")]
    assert labels["keep.me"] == "1"
    # The web service keeps its routing.
    assert "proxy_config" in services["odoo"]["labels"]
