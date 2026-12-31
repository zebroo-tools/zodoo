"""The metrics exporter reports whether Odoo still fetches mail.

An incoming mail server that gets switched off raises no error anywhere: the
cron simply has nothing to do. These tests pin the series an alert needs to
notice that, and that no mailbox name or error text ends up in them.

prometheus_client is only installed in the exporter image, so it is stubbed.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[4] / "dashboard" / "exporter" / "app.py"


class Gauge:
    def __init__(self, name, documentation, labels=()):
        self.name = name
        self.labels = list(labels)
        self.samples = {}

    def add_metric(self, labels, value):
        assert len(labels) == len(self.labels)
        self.samples[tuple(labels)] = value


class Cursor:
    """Answers the exporter's queries from a small in-memory description."""

    def __init__(self, tables, error_column=True):
        self.tables = tables
        self.error_column = error_column
        self.result = []
        self.queries = []

    def execute(self, query, params=None):
        self.queries.append(query)
        if "to_regclass" in query:
            table = params[0].removeprefix("public.")
            self.result = [(table in self.tables,)]
        elif "information_schema.columns" in query:
            self.result = [(self.error_column,)]
        else:
            table = query.split("FROM ")[-1].split()[0]
            self.result = self.tables[table]

    def fetchone(self):
        return self.result[0]

    def fetchall(self):
        return self.result

    def close(self):
        pass


@pytest.fixture
def exporter(monkeypatch):
    client = types.ModuleType("prometheus_client")
    client.start_http_server = None
    core = types.ModuleType("prometheus_client.core")
    core.REGISTRY = None
    core.GaugeMetricFamily = Gauge
    monkeypatch.setitem(sys.modules, "prometheus_client", client)
    monkeypatch.setitem(sys.modules, "prometheus_client.core", core)
    spec = importlib.util.spec_from_file_location("metrics_exporter", APP)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def collect(exporter, monkeypatch, cursor):
    conn = types.SimpleNamespace(cursor=lambda: cursor)
    monkeypatch.setattr(exporter, "_get_conn", lambda: conn)
    return {m.name: m for m in exporter.OdooCollector().collect()}


def test_reports_state_last_run_and_error_per_server(exporter, monkeypatch):
    cursor = Cursor(
        {
            "fetchmail_server": [
                (1, "outlook", True, 1000, 0),
                (2, "imap", False, 0, 900),
            ]
        }
    )
    metrics = collect(exporter, monkeypatch, cursor)
    assert metrics["odoo_db_up"].samples == {(): 1.0}
    one, two = ("1", "outlook"), ("2", "imap")
    assert metrics["odoo_fetchmail_enabled"].samples == {one: 1.0, two: 0.0}
    assert metrics["odoo_fetchmail_last_run_timestamp_seconds"].samples == {
        one: 1000.0,
        two: 0.0,
    }
    assert metrics["odoo_fetchmail_error_timestamp_seconds"].samples == {
        one: 0.0,
        two: 900.0,
    }


def test_mailbox_name_and_error_text_are_never_queried(exporter):
    cursor = Cursor({"fetchmail_server": []})
    exporter._fetchmail_rows(cursor)
    query = cursor.queries[-1]
    for column in ("name", "error_message", '"user"', "password", "token"):
        assert column not in query


def test_odoo_without_error_date_omits_only_the_error(exporter, monkeypatch):
    cursor = Cursor(
        {"fetchmail_server": [(1, "imap", True, 1000, None)]},
        error_column=False,
    )
    metrics = collect(exporter, monkeypatch, cursor)
    assert "error_date" not in cursor.queries[-1]
    assert metrics["odoo_db_up"].samples == {(): 1.0}
    assert metrics["odoo_fetchmail_enabled"].samples
    assert not metrics["odoo_fetchmail_error_timestamp_seconds"].samples


def test_newest_message_per_type(exporter, monkeypatch):
    cursor = Cursor(
        {"mail_message": [("email", 3, 1234.5), ("comment", 2, None)]}
    )
    metrics = collect(exporter, monkeypatch, cursor)
    assert metrics["odoo_mail_messages"].samples == {
        ("email",): 3.0,
        ("comment",): 2.0,
    }
    last = metrics["odoo_mail_message_last_timestamp_seconds"]
    assert last.samples == {("email",): 1234.5}


def test_database_without_mail_module_reports_nothing(exporter, monkeypatch):
    metrics = collect(exporter, monkeypatch, Cursor({}))
    assert metrics["odoo_db_up"].samples == {(): 1.0}
    assert not metrics["odoo_fetchmail_enabled"].samples
