"""Static checks on the dashboard stack definition.

These guard settings that newer image versions changed underneath us. They
read the compose file and need no Docker.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from zodoo import lib_host_cadvisor

REPO_ROOT = Path(__file__).resolve().parents[4]
COMPOSE = REPO_ROOT / "dashboard" / "docker-compose.yml"


def _service(name):
    return yaml.safe_load(COMPOSE.read_text())["services"][name]


def test_postgres_exporter_queries_passed_as_flag():
    # PG_EXPORTER_EXTEND_QUERY_PATH is removed in postgres-exporter 0.22;
    # the custom queries would silently stop being loaded.
    svc = _service("postgres_exporter")
    assert "--extend.query-path=/etc/postgres_exporter/queries.yml" in (
        svc["command"]
    )
    assert "PG_EXPORTER_EXTEND_QUERY_PATH" not in (
        svc.get("environment") or {}
    )


def test_postgres_exporter_keeps_standalone_collectors_off():
    # Since 0.20 these collectors are no longer covered by
    # --disable-default-metrics and would add unused series.
    command = _service("postgres_exporter")["command"]
    for collector in (
        "settings",
        "stat_activity",
        "stat_archiver",
        "stat_replication",
        "replication_slots",
    ):
        assert f"--no-collector.{collector}" in command


def test_cadvisor_image_from_ghcr():
    # gcr.io/cadvisor has no releases after v0.55.1.
    assert lib_host_cadvisor.ABBILD.startswith("ghcr.io/google/cadvisor:")
