"""Unit tests for the web handover in `odoo/bin/supervisor.py`.

A handover starts a second web process on other ports, points the proxy at
it (odoo_port_offset in proxy_exchange) and retires the old process once its
open requests are done. These tests cover the state machine and the helpers
without docker.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT / "odoo" / "bin"))

import supervisor as sup  # noqa: E402


class FakeRole:
    """Stands in for sup.Role: no subprocess, just the state."""

    def __init__(self, name, spec=None, alive=True):
        self.name = name
        self.spec = spec or {"env": {}}
        self.want_running = True
        self.alive = alive
        self.events = []
        self.backoff = 0

    @property
    def slot(self):
        return self.spec["env"].get("ZODOO_WEB_SLOT", "a")

    def spawn(self):
        self.events.append("spawn")
        self.alive = True

    def stop(self, timeout=None):
        self.events.append("stop")
        self.alive = False

    def is_alive(self):
        return self.alive

    def status(self):
        return {"name": self.name, "alive": self.alive}


@pytest.fixture
def supervisor(tmp_path, monkeypatch):
    monkeypatch.setattr(sup, "PROXY_EXCHANGE_DIR", tmp_path)
    monkeypatch.setattr(sup, "PORT_OFFSET_FILE", tmp_path / "odoo_port_offset")
    monkeypatch.setenv("ODOO_HANDOVER_SWITCH_WAIT_S", "0")
    monkeypatch.setenv("ODOO_HANDOVER_DRAIN_TIMEOUT_S", "0")
    monkeypatch.setenv("ODOO_HANDOVER_PORT_OFFSET", "100")
    monkeypatch.setattr(sup, "Role", FakeRole)
    monkeypatch.setattr(
        sup, "_wait_http_ready", lambda port, timeout, is_alive: (True, None)
    )
    monkeypatch.setattr(sup, "_established_connections", lambda port: 0)

    s = sup.Supervisor.__new__(sup.Supervisor)
    s.roles = {
        "web": FakeRole("web"),
        "cronjobs": FakeRole("cronjobs"),
        "queuejobs": FakeRole("queuejobs", alive=False),
    }
    s.roles["queuejobs"].want_running = False
    s._shutdown = threading.Event()
    s._sock = None
    s.standby = None
    s.retiring = None
    s._handover_lock = threading.Lock()
    return s


def _offset(s):
    return int(sup.PORT_OFFSET_FILE.read_text())


class TestSlots:
    def test_slot_b_gets_offset_and_own_pidfile_name(self, monkeypatch):
        monkeypatch.setenv("ODOO_HANDOVER_PORT_OFFSET", "100")
        monkeypatch.setattr(sup, "Role", FakeRole)
        role = sup._web_role_for_slot("b", standby=True)
        assert role.name == "web-b"
        assert role.spec["env"]["ZODOO_WEB_PORT_OFFSET"] == "100"
        assert role.spec["env"]["ZODOO_WEB_STANDBY"] == "1"
        # the shared ROLES spec must stay untouched
        assert "ZODOO_WEB_SLOT" not in sup.ROLES["web"]["env"]

    def test_slot_a_has_no_offset(self, monkeypatch):
        monkeypatch.setattr(sup, "Role", FakeRole)
        role = sup._web_role_for_slot("a")
        assert role.name == "web"
        assert role.spec["env"]["ZODOO_WEB_PORT_OFFSET"] == "0"

    def test_http_port(self, monkeypatch):
        monkeypatch.setenv("INTERNAL_ODOO_PORT", "8069")
        monkeypatch.setenv("ODOO_HANDOVER_PORT_OFFSET", "100")
        assert sup._web_http_port("a") == 8069
        assert sup._web_http_port("b") == 8169

    def test_invalid_offset_fails_loud(self, monkeypatch):
        monkeypatch.setenv("ODOO_HANDOVER_PORT_OFFSET", "0")
        with pytest.raises(ValueError):
            sup._slot_offset("b")


class TestHandover:
    def test_full_handover_switches_proxy_and_stops_old(self, supervisor):
        old = supervisor.roles["web"]
        reply = supervisor.handover()
        assert reply["ok"], reply
        new = supervisor.roles["web"]
        assert new is not old
        assert new.slot == "b"
        assert "ZODOO_WEB_STANDBY" not in new.spec["env"]
        assert _offset(supervisor) == 100
        assert old.events == ["stop"]
        assert old.want_running is False
        assert supervisor.standby is None
        assert supervisor.retiring is None
        # cron workers pick up the new code, disabled queuejobs stay off
        assert supervisor.roles["cronjobs"].events == ["stop", "spawn"]
        assert supervisor.roles["queuejobs"].events == []

    def test_second_handover_goes_back_to_slot_a(self, supervisor):
        assert supervisor.handover()["ok"]
        assert supervisor.handover()["ok"]
        assert supervisor.web_slot == "a"
        assert _offset(supervisor) == 0

    def test_failed_standby_keeps_old_web(self, supervisor, monkeypatch):
        monkeypatch.setattr(
            sup,
            "_wait_http_ready",
            lambda port, timeout, is_alive: (False, "boom"),
        )
        old = supervisor.roles["web"]
        reply = supervisor.handover()
        assert not reply["ok"]
        assert "boom" in reply["error"]
        assert supervisor.roles["web"] is old
        assert supervisor.standby is None
        assert not sup.PORT_OFFSET_FILE.exists()

    def test_switch_without_standby_is_refused(self, supervisor):
        assert not supervisor.handover_switch()["ok"]

    def test_standby_twice_is_refused(self, supervisor):
        assert supervisor.handover_standby()["ok"]
        assert not supervisor.handover_standby()["ok"]

    def test_abort_after_switch_routes_back(self, supervisor):
        old = supervisor.roles["web"]
        assert supervisor.handover_standby()["ok"]
        assert supervisor.handover_switch()["ok"]
        new = supervisor.roles["web"]
        reply = supervisor.handover_abort()
        assert reply["ok"], reply
        assert supervisor.roles["web"] is old
        assert old.want_running is True
        assert _offset(supervisor) == 0
        assert new.events[-1] == "stop"

    def test_abort_standby_only_stops_standby(self, supervisor):
        old = supervisor.roles["web"]
        assert supervisor.handover_standby()["ok"]
        standby = supervisor.standby
        assert supervisor.handover_abort()["ok"]
        assert standby.events[-1] == "stop"
        assert supervisor.roles["web"] is old
        assert old.events == []

    def test_no_proxy_exchange_refuses(
        self, supervisor, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(sup, "PROXY_EXCHANGE_DIR", tmp_path / "missing")
        assert not supervisor.handover_standby()["ok"]

    def test_parallel_steps_are_refused(self, supervisor):
        supervisor._handover_lock.acquire()
        reply = supervisor._handle_cmd("standby")
        assert not reply["ok"]
        assert "running" in reply["error"]

    def test_status_reports_slot(self, supervisor, monkeypatch):
        monkeypatch.setenv("INTERNAL_ODOO_PORT", "8069")
        reply = supervisor._handle_cmd("status")
        assert reply["handover"]["web_slot"] == "a"
        assert reply["handover"]["web_port"] == 8069


class TestDrain:
    TCP = (
        "  sl  local_address rem_address   st tx_queue rx_queue\n"
        # 8069 = 0x1F85, established
        "   0: 0100007F:1F85 0100007F:C350 01 00000000:00000000\n"
        # 8069, listen (0A) — not a request
        "   1: 00000000:1F85 00000000:0000 0A 00000000:00000000\n"
        # 8169 = 0x1FE9, established
        "   2: 0100007F:1FE9 0100007F:C351 01 00000000:00000000\n"
    )

    def test_counts_only_established_on_port(self, tmp_path):
        (tmp_path / "net").mkdir()
        (tmp_path / "net" / "tcp").write_text(self.TCP)
        assert sup._established_connections(8069, proc=tmp_path) == 1
        assert sup._established_connections(8169, proc=tmp_path) == 1
        assert sup._established_connections(8072, proc=tmp_path) == 0

    def test_wait_drained_returns_open_count_on_timeout(self, monkeypatch):
        monkeypatch.setattr(sup, "_established_connections", lambda port: 2)
        assert sup._wait_drained(8069, 0, wait=lambda s: None) == 2

    def test_wait_drained_stops_when_empty(self, monkeypatch):
        counts = iter([2, 1, 0])
        monkeypatch.setattr(
            sup, "_established_connections", lambda port: next(counts)
        )
        assert sup._wait_drained(8069, 60, wait=lambda s: None) == 0


def test_port_offset_file_is_replaced_atomically(tmp_path):
    target = tmp_path / "odoo_port_offset"
    sup._write_port_offset(100, path=target)
    assert target.read_text() == "100\n"
    assert not (tmp_path / "odoo_port_offset.tmp").exists()
