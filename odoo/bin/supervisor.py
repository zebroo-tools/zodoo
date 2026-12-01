"""Zodoo supervisor — PID 1 of the consolidated odoo container.

Replaces the former separate containers odoo / odoo_cronjobs / odoo_queuejobs
/ odoo_update / odoo_debug. Spawns one child per enabled role (web, cronjobs,
queuejobs) and manages their lifecycle. Listens on a unix socket for control
commands sent by the host CLI via `docker exec`.

Two modes:

  supervisor.py                       # daemon (PID 1)
  supervisor.py <cmd> [<role>]        # client — talks to the socket:
                                      #   status | restart <role> |
                                      #   start <role> | stop <role> |
                                      #   shutdown
"""

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

SOCKET_PATH = "/var/run/zodoo-supervisor.sock"
# Web handover verbs: start a second web process next to the running one,
# switch the proxy to it, then retire the old one. Each step is its own verb
# so a caller can stop in between (e.g. scan new modules before the switch);
# `handover` runs standby + switch + retire in one go.
HANDOVER_VERBS = (
    "standby",
    "scan-modules",
    "switch",
    "retire",
    "abort",
    "handover",
)
CLIENT_VERBS = (
    "status",
    "restart",
    "start",
    "stop",
    "shutdown",
) + HANDOVER_VERBS
# Read by the proxy (odoo/proxy/template.lua, as
# /var/proxy_exchange/odoo_port_offset): the port offset of the web slot
# that gets the traffic. 0 = slot a (the ports from the odoo config).
PROXY_EXCHANGE_DIR = Path("/var/run/proxy_exchange")
PORT_OFFSET_FILE = PROXY_EXCHANGE_DIR / "odoo_port_offset"
WEB_SLOTS = ("a", "b")
ZODOO_PYTHON = os.environ.get(
    "ZODOO_PYTHON", "/opt/zodoo_pipx/venvs/zodoo/bin/python3"
)
RUN_PY = "/odoolib/run.py"
UPDATE_PY = "/odoolib/update_on_startup.py"
# Runs prepare_run_shared (config-file rendering) once before roles spawn,
# in an isolated subprocess so the heavy tools.py import doesn't get pulled
# into PID 1.
PREPARE_SHARED_CMD = (
    "import sys; sys.path.insert(0, '/odoolib'); "
    "from tools import prepare_run_shared; prepare_run_shared()"
)
# Runs pregenerate_assets_if_web (asset-bundle pre-generation via an
# isolated odoo-shell subprocess) once BEFORE any role spawns. Doing
# this in the supervisor — not in the web role's run.py — guarantees a
# single web-shell process owns the asset write window with no cron /
# queuejob workers running yet. Always runs when the web role is
# enabled (no opt-in env var).
PREGENERATE_CMD = (
    "import sys; sys.path.insert(0, '/odoolib'); "
    "from tools import pregenerate_assets_if_web; pregenerate_assets_if_web()"
)
GRACE_SECONDS = 30
BACKOFF_INITIAL = 1.0
BACKOFF_MAX = 30.0

# Watchdog: stdout patterns from a worker role that indicate it has stopped
# making progress (cron thread crashed, DB connection lost and the loop is
# stuck retrying a poisoned pool, …). When matched on a watched role we
# respawn only that role — the web role is intentionally left untouched so
# a cron hiccup never takes the UI down. A user-initiated stop
# (`odoo kill odoo_cronjobs` → want_running=False) wins over the watchdog.
_WATCHDOG_PATTERNS = (
    "Exception in thread odoo.service.cron.cron",
    "server closed the connection unexpectedly",
    "could not connect to server",
    "connection already closed",
    "terminating connection due to administrator command",
    "SSL connection has been closed unexpectedly",
    "psycopg2.InterfaceError",
)
_WATCHDOG_ROLES = {"cronjobs", "queuejobs"}

# Role definitions. The run.py entrypoint reads IS_ODOO_CRONJOB /
# IS_ODOO_QUEUEJOB to pick the right odoo config file; for the web role
# neither is set and run.py falls through to config_webserver.
#
# `enabled_key` is the env-var that toggles the role. `enabled_probe`
# (optional) is an alternative gating function — when present, the role
# is enabled iff `enabled_probe()` returns True (used for queuejobs:
# the role spawns iff the `queue_job` module is actually installed in
# the project DB, replacing the legacy `RUN_ODOO_QUEUEJOBS` toggle).
ROLES = {
    "web": {
        "env": {},
        "enabled_key": "RUN_ODOO_WEB",
    },
    "cronjobs": {
        "env": {"IS_ODOO_CRONJOB": "1"},
        "enabled_key": "RUN_ODOO_CRONJOBS",
    },
    "queuejobs": {
        "env": {"IS_ODOO_QUEUEJOB": "1"},
        "enabled_probe": "queue_job_installed",
    },
}


def _log(msg):
    sys.stdout.write(f"[supervisor] {msg}\n")
    sys.stdout.flush()


def _env_truthy(key, default="1"):
    return os.environ.get(key, default) == "1"


_PROBES = {}


def _resolve_probe(name):
    """Lazy-import probes — keeps supervisor import-cheap when the probe
    backend (zodoo / postgres) isn't reachable yet."""
    if name == "queue_job_installed":
        from zodoo.odoo_config import _queue_job_installed

        return _queue_job_installed
    raise KeyError(f"unknown role probe: {name}")


# Gate states. "unknown" only happens for probe-gated roles whose probe
# raised — the DB is unreachable (right after an update, while postgres
# restarts). That is NOT the same as "this role must not run": treating it
# as a definitive off is how a queuejobs role goes silently missing.
GATE_ON = "on"
GATE_OFF = "off"
GATE_UNKNOWN = "unknown"

# An unknown gate is asked again from the supervise loop until it gives a
# definitive answer. Without this a queuejobs role whose probe hit a postgres
# that was not up yet at container start stayed disabled for good — observed
# on cicd-3dm: no queue job processed for ~23h after a container restart.
GATE_RECHECK_INITIAL = 5.0
GATE_RECHECK_MAX = 60.0


def _role_gate_state(spec):
    probe_name = spec.get("enabled_probe")
    if probe_name:
        try:
            probe = _PROBES.setdefault(probe_name, _resolve_probe(probe_name))
            return GATE_ON if probe() else GATE_OFF
        except Exception as ex:
            _log(f"role probe {probe_name!r} failed: {ex} — gate unknown")
            return GATE_UNKNOWN
    return GATE_ON if _env_truthy(spec["enabled_key"]) else GATE_OFF


def _is_role_enabled(spec):
    """A role runs only on a definitive yes — an unevaluable probe keeps it
    off (that is the long-standing behaviour), but callers that report back
    to a human can tell the two apart via `_role_gate_state`."""
    return _role_gate_state(spec) == GATE_ON


class Role:
    def __init__(self, name, spec):
        self.name = name
        self.spec = spec
        self.proc = None
        gate = _role_gate_state(spec)
        self.want_running = gate == GATE_ON
        # Timestamp of the next gate re-evaluation; None = no recheck pending.
        self.gate_recheck_at = None
        self.gate_recheck_delay = GATE_RECHECK_INITIAL
        if gate == GATE_UNKNOWN:
            self.arm_gate_recheck()
        self.backoff = BACKOFF_INITIAL
        self.last_spawn = 0.0
        self.respawn_requested = False
        self._log_thread = None
        self._lock = threading.Lock()

    @property
    def slot(self):
        """Web slot (a/b) of this role; see _web_role_for_slot."""
        return self.spec["env"].get("ZODOO_WEB_SLOT", "a")

    def spawn(self):
        with self._lock:
            if self.proc is not None and self.proc.poll() is None:
                return
            env = dict(os.environ)
            env.update(self.spec["env"])
            env["ZODOO_ROLE"] = self.name
            self.last_spawn = time.time()
            self.respawn_requested = False
            self.proc = subprocess.Popen(
                [ZODOO_PYTHON, RUN_PY],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                bufsize=1,
                text=True,
            )
            _log(f"[{self.name}] spawn — pid={self.proc.pid}")
            self._log_thread = threading.Thread(
                target=self._pump_logs, daemon=True
            )
            self._log_thread.start()

    def _pump_logs(self):
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        prefix = f"[{self.name}] "
        watched = self.name in _WATCHDOG_ROLES
        try:
            for line in proc.stdout:
                sys.stdout.write(prefix + line)
                sys.stdout.flush()
                # Guard against the old proc's pump thread setting the flag
                # after a fresh spawn — only the current generation may arm.
                if (
                    watched
                    and proc is self.proc
                    and not self.respawn_requested
                    and any(p in line for p in _WATCHDOG_PATTERNS)
                ):
                    _log(
                        f"[{self.name}] watchdog: stuck-pattern match "
                        f"→ requesting respawn"
                    )
                    self.respawn_requested = True
        except Exception as ex:
            _log(f"[{self.name}] log pump error: {ex}")

    def stop(self, timeout=GRACE_SECONDS):
        with self._lock:
            if self.proc is None or self.proc.poll() is not None:
                return
            _log(f"[{self.name}] stop (SIGTERM, grace {timeout}s)")
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            except ProcessLookupError:
                pass
        try:
            self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            _log(f"[{self.name}] grace expired, SIGKILL")
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.proc.wait()

    def is_alive(self):
        return self.proc is not None and self.proc.poll() is None

    def arm_gate_recheck(self):
        self.gate_recheck_delay = GATE_RECHECK_INITIAL
        self.gate_recheck_at = time.time() + self.gate_recheck_delay
        _log(
            f"[{self.name}] role gate unknown — rechecking in "
            f"{self.gate_recheck_delay:.0f}s"
        )

    def recheck_gate(self, now):
        """Re-evaluate an unknown gate once it is due.

        Returns True when the role should be spawned now. An unknown answer
        backs off (up to GATE_RECHECK_MAX) and keeps asking, because only a
        definitive on/off may end the wait.
        """
        if self.gate_recheck_at is None or now < self.gate_recheck_at:
            return False
        gate = _role_gate_state(self.spec)
        if gate == GATE_UNKNOWN:
            self.gate_recheck_delay = min(
                self.gate_recheck_delay * 2, GATE_RECHECK_MAX
            )
            self.gate_recheck_at = now + self.gate_recheck_delay
            _log(
                f"[{self.name}] role gate still unknown — next check in "
                f"{self.gate_recheck_delay:.0f}s"
            )
            return False
        self.gate_recheck_at = None
        if gate == GATE_OFF:
            _log(f"[{self.name}] role gate resolved: off — stays disabled")
            return False
        _log(f"[{self.name}] role gate resolved: on — starting role")
        self.want_running = True
        self.backoff = BACKOFF_INITIAL
        return True

    def gate_allows_running(self):
        """Re-evaluate the role gate — probe *and* env-var gated roles.

        For probe-gated roles the probe is asked again: the answer can change
        at runtime (a module gets uninstalled) and a stale True must not keep
        a role alive that has decided, in its own child process, that it must
        not run.

        Env-gated roles are checked here too. It used to return True for them
        unconditionally ("their gate is static, evaluated once at
        construction"), which was wrong for every gate that a *later* caller
        can flip on: `odoo update` unconditionally does `supervisor.py start
        cronjobs` at the end, so on an instance with RUN_ODOO_CRONJOBS=0 the
        role got want_running=True, the child exited straight away ("Cronjobs
        shall not run. Good-bye!") and was respawned about twice a second —
        forever, burning ~50% of a core (observed for 7 days on a staging
        instance). The gate is the same one the child itself evaluates, so
        asking it here keeps the two in sync.
        """
        return _is_role_enabled(self.spec)

    def reap_if_dead(self):
        """Return True if child has exited since last check."""
        if self.proc is None:
            return False
        rc = self.proc.poll()
        if rc is None:
            return False
        _log(f"[{self.name}] exited rc={rc}")
        self.proc = None
        return True

    def status(self):
        if self.proc is None:
            return {
                "name": self.name,
                "want_running": self.want_running,
                "gate_pending": self.gate_recheck_at is not None,
                "alive": False,
                "pid": None,
            }
        return {
            "name": self.name,
            "want_running": self.want_running,
            "gate_pending": self.gate_recheck_at is not None,
            "alive": self.proc.poll() is None,
            "pid": self.proc.pid,
            "returncode": self.proc.poll(),
        }


# ---------------------------------------------------------------------
# Web handover helpers
# ---------------------------------------------------------------------


def _env_int(key, default):
    value = os.environ.get(key, "").strip()
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        raise ValueError(f"{key} must be an integer, got {value!r}")


def _other_slot(slot):
    return "b" if slot == "a" else "a"


def _slot_offset(slot):
    """Port offset of a web slot. Slot a uses the ports from the odoo
    config, slot b the same ports + ODOO_HANDOVER_PORT_OFFSET."""
    if slot == "a":
        return 0
    offset = _env_int("ODOO_HANDOVER_PORT_OFFSET", 100)
    if offset <= 0:
        raise ValueError("ODOO_HANDOVER_PORT_OFFSET must be > 0")
    return offset


def _web_http_port(slot):
    return _env_int("INTERNAL_ODOO_PORT", 8069) + _slot_offset(slot)


def _web_role_for_slot(slot, standby=False):
    """A web Role that listens on the ports of `slot`.

    The role name ends up in ZODOO_ROLE and therefore in the pidfile name
    (/tmp/odoo.<role>.pid): both web processes must have their own pidfile,
    otherwise the new one kills the old one at startup (kill_odoo).
    ZODOO_WEB_STANDBY keeps the new process from touching the proxy warmup
    gate — the old process still serves the traffic.
    """
    spec = dict(ROLES["web"])
    env = dict(spec["env"])
    env["ZODOO_WEB_SLOT"] = slot
    env["ZODOO_WEB_PORT_OFFSET"] = str(_slot_offset(slot))
    if standby:
        env["ZODOO_WEB_STANDBY"] = "1"
    spec["env"] = env
    return Role("web" if slot == "a" else "web-b", spec)


def _write_port_offset(offset, path=None):
    path = Path(path or PORT_OFFSET_FILE)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(f"{offset}\n")
    tmp.chmod(0o644)
    # rename: the proxy never reads a half-written file
    tmp.replace(path)


def _wait_http_ready(port, timeout, is_alive):
    """Poll the warmup path on `port` until it answers 200.

    Returns (True, None) or (False, reason). Stops early when the process
    died — no point in waiting the full timeout for a crashed odoo-bin.
    """
    import urllib.request

    path = os.environ.get("ODOO_WARMUP_PATH") or "/web/login"
    if not path.startswith("/"):
        path = "/" + path
    url = f"http://127.0.0.1:{port}{path}"
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        if not is_alive():
            return False, "the new web process exited"
        try:
            with urllib.request.urlopen(url, timeout=30) as resp:
                if resp.status == 200:
                    return True, None
                last = f"HTTP {resp.status}"
        except Exception as ex:
            last = str(ex)
        time.sleep(1.0)
    return False, f"{url} not ready after {timeout}s: {last}"


def _established_connections(port, proc=Path("/proc")):
    """Number of ESTABLISHED TCP connections whose local port is `port`.

    These are the requests the old web process is still answering. The
    proxy opens a new upstream connection per request, so the count drops
    to 0 once the in-flight requests are done.
    """
    count = 0
    for name in ("net/tcp", "net/tcp6"):
        try:
            lines = (proc / name).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            if len(parts) < 4 or parts[3] != "01":  # 01 = ESTABLISHED
                continue
            try:
                local_port = int(parts[1].rsplit(":", 1)[1], 16)
            except (IndexError, ValueError):
                continue
            if local_port == port:
                count += 1
    return count


def _wait_drained(port, timeout, wait=time.sleep):
    """Wait until no request is open on `port`. Returns the number of
    connections that were still open when the timeout hit (0 = drained)."""
    deadline = time.time() + timeout
    while True:
        open_conns = _established_connections(port)
        if not open_conns or time.time() >= deadline:
            return open_conns
        wait(1.0)


# Runs ir.module.module.update_list() in an isolated odoo-shell subprocess.
# ZODOO_ROLE gives it its own pidfile name, so nothing here can touch the
# pidfile of a running web process.
SCAN_MODULES_CMD = (
    "import sys; sys.path.insert(0, '/odoolib'); "
    "from tools import _run_shell_cmd; "
    "sys.exit(_run_shell_cmd("
    "\"env['ir.module.module'].update_list(); env.cr.commit()\"))"
)


class Supervisor:
    def __init__(self):
        self.roles = {n: Role(n, s) for n, s in ROLES.items()}
        self._shutdown = threading.Event()
        self._sock = None
        # Web handover state. `standby`: started, not yet switched to.
        # `retiring`: switched away from, still finishing its requests.
        self.standby = None
        self.retiring = None
        self._handover_lock = threading.Lock()

    @property
    def web_slot(self):
        return self.roles["web"].slot

    # ------------------------------------------------------------------
    # Web handover
    # ------------------------------------------------------------------

    def handover_status(self):
        return {
            "web_slot": self.web_slot,
            "web_port": _web_http_port(self.web_slot),
            "standby": self.standby.status() if self.standby else None,
            "retiring": self.retiring.status() if self.retiring else None,
        }

    def handover_standby(self):
        if self.standby is not None:
            return {
                "ok": False,
                "error": "a standby web process exists already — "
                "run switch or abort",
            }
        if self.retiring is not None:
            return {
                "ok": False,
                "error": "the last handover is not finished — run retire "
                "or abort",
            }
        if not PROXY_EXCHANGE_DIR.exists():
            return {
                "ok": False,
                "error": f"{PROXY_EXCHANGE_DIR} is not mounted — without "
                "the zodoo proxy there is nothing to switch",
            }
        web = self.roles["web"]
        if not (web.want_running and web.is_alive()):
            return {"ok": False, "error": "the web role is not running"}
        slot = _other_slot(web.slot)
        role = _web_role_for_slot(slot, standby=True)
        port = _web_http_port(slot)
        _log(f"[handover] standby: starting web slot {slot} on port {port}")
        self.standby = role
        role.spawn()
        ok, reason = _wait_http_ready(
            port,
            _env_int("ODOO_HANDOVER_READY_TIMEOUT_S", 300),
            role.is_alive,
        )
        if not ok:
            _log(f"[handover] standby failed: {reason}")
            role.stop()
            self.standby = None
            return {"ok": False, "error": f"standby failed: {reason}"}
        _log(f"[handover] standby: slot {slot} answers on port {port}")
        return {
            "ok": True,
            "msg": f"standby web slot {slot} ready on port {port}",
        }

    def handover_scan_modules(self):
        _log("[handover] scanning addons paths (update_list)")
        env = dict(os.environ)
        env["ZODOO_ROLE"] = "scan-modules"
        rc = subprocess.run(
            [ZODOO_PYTHON, "-c", SCAN_MODULES_CMD], cwd="/opt/src", env=env
        ).returncode
        if rc:
            return {"ok": False, "error": f"update_list failed (rc={rc})"}
        return {"ok": True, "msg": "module list updated"}

    def _route_to(self, slot):
        _write_port_offset(_slot_offset(slot))
        # The proxy re-reads the file at most once per second.
        self._shutdown.wait(_env_int("ODOO_HANDOVER_SWITCH_WAIT_S", 3))

    def handover_switch(self):
        new = self.standby
        if new is None or not new.is_alive():
            return {
                "ok": False,
                "error": "no running standby web process — run standby first",
            }
        old = self.roles["web"]
        _log(f"[handover] switch: proxy → web slot {new.slot}")
        self._route_to(new.slot)
        # Order matters: old must not be respawned by the supervise loop
        # once it is out of self.roles and gets stopped by retire.
        old.want_running = False
        new.want_running = True
        # From now on it is the active web role: a later respawn (crash,
        # `odoo update`) must gate the proxy like any web start.
        new.spec["env"].pop("ZODOO_WEB_STANDBY", None)
        self.roles["web"] = new
        self.standby = None
        self.retiring = old
        return {
            "ok": True,
            "msg": f"proxy switched to web slot {new.slot} "
            f"(port {_web_http_port(new.slot)})",
        }

    def _drain_and_stop(self, role):
        port = _web_http_port(role.slot)
        left = _wait_drained(
            port, _env_int("ODOO_HANDOVER_DRAIN_TIMEOUT_S", 120)
        )
        if left:
            _log(
                f"[handover] {left} request(s) still open on port {port} "
                f"after the drain timeout — stopping anyway"
            )
        role.stop()
        return left

    def handover_retire(self):
        old = self.retiring
        if old is None:
            return {"ok": True, "noop": True, "msg": "nothing to retire"}
        _log(f"[handover] retire: draining web slot {old.slot}")
        left = self._drain_and_stop(old)
        self.retiring = None
        # Cron and queue job workers still run the old code; restart them.
        # They serve no HTTP traffic, a short gap there is not a downtime.
        restarted = []
        for name in ("cronjobs", "queuejobs"):
            role = self.roles[name]
            if role.want_running and role.is_alive():
                role.stop()
                role.backoff = BACKOFF_INITIAL
                role.spawn()
                restarted.append(name)
        msg = f"web slot {old.slot} stopped"
        if left:
            msg += f" ({left} request(s) cut off after drain timeout)"
        if restarted:
            msg += f"; restarted {', '.join(restarted)}"
        return {"ok": True, "msg": msg}

    def handover_abort(self):
        if self.standby is not None:
            role, self.standby = self.standby, None
            role.stop()
            return {"ok": True, "msg": f"standby web slot {role.slot} stopped"}
        if self.retiring is not None:
            old, new = self.retiring, self.roles["web"]
            if not old.is_alive():
                return {
                    "ok": False,
                    "error": f"web slot {old.slot} is not running any "
                    "more — cannot switch back",
                }
            _log(f"[handover] abort: proxy back → web slot {old.slot}")
            self._route_to(old.slot)
            new.want_running = False
            old.want_running = True
            self.roles["web"] = old
            self.retiring = None
            self._drain_and_stop(new)
            return {
                "ok": True,
                "msg": f"switched back to web slot {old.slot}",
            }
        return {"ok": True, "noop": True, "msg": "no handover in progress"}

    def handover(self, scan_modules=False):
        steps = [self.handover_standby]
        if scan_modules:
            steps.append(self.handover_scan_modules)
        steps += [self.handover_switch, self.handover_retire]
        msgs = []
        for step in steps:
            reply = step()
            if not reply.get("ok"):
                if self.standby is not None:
                    self.handover_abort()
                reply["error"] = "; ".join(msgs + [reply["error"]])
                return reply
            msgs.append(reply["msg"])
        return {"ok": True, "msg": "; ".join(msgs)}

    def _handle_handover(self, verb, arg):
        if not self._handover_lock.acquire(blocking=False):
            return {"ok": False, "error": "another handover step is running"}
        try:
            if verb == "handover":
                return self.handover(scan_modules=(arg == "scan-modules"))
            return {
                "standby": self.handover_standby,
                "scan-modules": self.handover_scan_modules,
                "switch": self.handover_switch,
                "retire": self.handover_retire,
                "abort": self.handover_abort,
            }[verb]()
        except Exception as ex:
            _log(f"[handover] {verb} failed: {ex}")
            return {"ok": False, "error": f"{verb} failed: {ex}"}
        finally:
            self._handover_lock.release()

    # ------------------------------------------------------------------
    # Role lifecycle
    # ------------------------------------------------------------------

    def start_enabled(self):
        """Spawn all enabled roles in parallel. Web's HTTP-warmup loop
        (pregenerate + Phase 2/3 in odoo/bin/tools.py) only gates the
        external nginx proxy, not the local cron/queuejob roles —
        background workers can settle their own caches the first time
        they hit the DB; there's no need to hold them back during a
        web restart.
        """
        enabled = [n for n, r in self.roles.items() if r.want_running]
        disabled = [n for n, r in self.roles.items() if not r.want_running]
        _log(f"roles: enabled={enabled or '∅'} disabled={disabled or '∅'}")
        if not enabled:
            _log("no roles to spawn")
            return
        _log(f"spawning roles: {enabled}")
        for name in enabled:
            self.roles[name].spawn()

    def supervise_loop(self):
        """Reap children and respawn per policy (restart: on-failure).

        Also services watchdog respawn requests posted by `_pump_logs` for
        watched worker roles (cronjobs/queuejobs). A respawn request that
        coincides with `want_running=False` (user did `odoo kill
        odoo_cronjobs`) is dropped — the user's stop intent wins.
        """
        while not self._shutdown.is_set():
            for role in self.roles.values():
                if role.respawn_requested:
                    role.respawn_requested = False
                    if not role.want_running:
                        _log(
                            f"[{role.name}] watchdog: ignored "
                            f"(want_running=False — user stopped it)"
                        )
                    else:
                        _log(f"[{role.name}] watchdog: respawning")
                        role.stop()
                        role.backoff = BACKOFF_INITIAL
                        if not self._shutdown.is_set():
                            role.spawn()
                    continue
                if role.reap_if_dead() and role.want_running:
                    # A gated-off role must not be respawned. Without this the
                    # role turns into a spawn loop once something has set
                    # want_running (control socket `start`, watchdog): the
                    # child re-checks the same gate, exits cleanly, gets
                    # reaped, gets respawned — once per second, forever. Each
                    # of those starts runs prepare_run_shared/kill_odoo and
                    # therefore also kills the web workers.
                    if not role.gate_allows_running():
                        _log(
                            f"[{role.name}] role gate is off — not "
                            f"respawning (want_running -> False)"
                        )
                        role.want_running = False
                        continue
                    # No rc-based "it exited cleanly, so it meant it"
                    # shortcut here: run.py returns exec_odoo()'s rc instead
                    # of exiting with it, so EVERY role child exits 0 — a
                    # crashed odoo-bin (port 8069 still held after a restart,
                    # an addon raising at import) is indistinguishable from a
                    # gate refusal. Only the gate above may stop a respawn;
                    # everything else keeps the backoff loop, which is what
                    # recovers from those crashes.
                    since = time.time() - role.last_spawn
                    # Exponential backoff on tight crash loops.
                    if since < role.backoff:
                        _log(
                            f"[{role.name}] crashed after "
                            f"{since:.1f}s, backoff {role.backoff:.1f}s"
                        )
                        self._shutdown.wait(role.backoff)
                        role.backoff = min(role.backoff * 2, BACKOFF_MAX)
                    else:
                        role.backoff = BACKOFF_INITIAL
                    if not self._shutdown.is_set():
                        role.spawn()
            now = time.time()
            for role in self.roles.values():
                if role.recheck_gate(now) and not self._shutdown.is_set():
                    role.spawn()
            self._shutdown.wait(1.0)

    def shutdown_all(self):
        self._shutdown.set()
        threads = []
        for role in list(self.roles.values()) + [self.standby, self.retiring]:
            if role is not None and role.is_alive():
                t = threading.Thread(target=role.stop)
                t.start()
                threads.append(t)
        for t in threads:
            t.join()

    # ------------------------------------------------------------------
    # Control socket
    # ------------------------------------------------------------------

    def _handle_cmd(self, line):
        parts = line.strip().split()
        if not parts:
            return {"ok": False, "error": "empty command"}
        verb = parts[0]
        arg = parts[1] if len(parts) > 1 else None

        if verb == "status":
            return {
                "ok": True,
                "roles": [r.status() for r in self.roles.values()],
                "handover": self.handover_status(),
            }

        if verb in HANDOVER_VERBS:
            return self._handle_handover(verb, arg)

        if verb == "shutdown":
            threading.Thread(target=self.shutdown_all, daemon=True).start()
            return {"ok": True, "msg": "shutting down"}

        if verb in ("restart", "start", "stop"):
            if arg is None or arg not in self.roles:
                return {
                    "ok": False,
                    "error": f"unknown role: {arg}",
                }
            role = self.roles[arg]
            if verb in ("start", "restart"):
                # Refuse to start a role whose gate says it must not run —
                # otherwise `start queuejobs` on a project without the
                # `queue_job` module (or `start cronjobs` with
                # RUN_ODOO_CRONJOBS=0) arms a permanent respawn loop.
                gate = _role_gate_state(role.spec)
                if gate == GATE_OFF:
                    # ok=True: the caller asked for a state that is already
                    # reached ("this role must not run"), so this is a no-op,
                    # not a failure. `odoo update` starts all three roles
                    # unconditionally at the end and would otherwise take the
                    # error as "supervisor cannot do it" and fall back to
                    # compose-level ops on service names that no longer
                    # exist.
                    return {
                        "ok": True,
                        "noop": True,
                        "msg": (
                            f"{arg} is disabled (role gate off) — "
                            f"not started"
                        ),
                    }
                if gate == GATE_UNKNOWN:
                    # Could not evaluate the gate (probe DB unreachable).
                    # Stays an error so the caller warns, but the supervise
                    # loop keeps asking and starts the role once it can.
                    if not role.want_running:
                        role.arm_gate_recheck()
                    return {
                        "ok": False,
                        "error": (
                            f"{arg}: role gate could not be evaluated — "
                            f"not started yet, retrying automatically"
                        ),
                    }
                role.gate_recheck_at = None
            if verb == "stop":
                # The user's stop wins over a pending recheck.
                role.gate_recheck_at = None
                role.want_running = False
                role.stop()
                return {"ok": True, "msg": f"{arg} stopped"}
            if verb == "start":
                role.want_running = True
                role.backoff = BACKOFF_INITIAL
                role.spawn()
                return {"ok": True, "msg": f"{arg} started"}
            if verb == "restart":
                role.want_running = True
                role.backoff = BACKOFF_INITIAL
                role.stop()
                role.spawn()
                return {"ok": True, "msg": f"{arg} restarted"}

        return {"ok": False, "error": f"unknown verb: {verb}"}

    def _socket_server(self):
        if os.path.exists(SOCKET_PATH):
            os.unlink(SOCKET_PATH)
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(SOCKET_PATH)
        os.chmod(SOCKET_PATH, 0o666)
        self._sock.listen(5)
        _log(f"control socket listening on {SOCKET_PATH}")
        while not self._shutdown.is_set():
            try:
                self._sock.settimeout(1.0)
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            # One thread per connection: a handover step takes minutes and
            # must not block `status` and the other verbs meanwhile.
            threading.Thread(
                target=self._serve_conn, args=(conn,), daemon=True
            ).start()

    def _serve_conn(self, conn):
        try:
            conn.settimeout(5.0)
            data = conn.recv(4096).decode("utf-8", "replace")
            reply = self._handle_cmd(data)
            conn.sendall(json.dumps(reply).encode("utf-8") + b"\n")
        except Exception as ex:
            _log(f"socket handler error: {ex}")
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Signals
    # ------------------------------------------------------------------

    def _install_signals(self):
        def handler(signum, _frame):
            _log(f"received signal {signum}, shutting down")
            self.shutdown_all()

        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGINT, handler)

    # ------------------------------------------------------------------
    # Main
    # ------------------------------------------------------------------

    def run(self):
        _log("starting")
        self._install_signals()

        # Touch the proxy-gate sentinel as the *very first* thing in the
        # container lifecycle (before prepare_run_shared, before role
        # spawn) so external traffic gets the warming-up page during the
        # 20–50 s where Odoo isn't listening yet. Idempotent with the
        # touch in run.py. Skipped in DEVMODE (no warmup loop will run,
        # and we don't want devs staring at a maintenance page) and for
        # cron/queuejob-only containers (no web role → no one would
        # clear the sentinel).
        # Only DEVMODE (Odoo's own dev flag) skips the warmup gate.
        # ZODOO_DEVMODE is a different concept — it just toggles whether
        # the zodoo CLI tracks the current git branch vs. a stable tag,
        # has nothing to do with how Odoo itself runs, and must NOT
        # disable the proxy gate.
        devmode = os.environ.get("DEVMODE") == "1"
        web_role = self.roles.get("web")
        if web_role and web_role.want_running and not devmode:
            try:
                p = Path("/var/run/proxy_exchange/warmup_in_progress")
                p.parent.mkdir(parents=True, exist_ok=True)
                p.touch()
                _log(f"  ▸ touched warmup-gate sentinel {p}")
            except Exception as e:
                _log(f"  ▸ could not touch warmup-gate sentinel: {e}")

        if _env_truthy("UPDATE_ON_STARTUP", "0"):
            _log("UPDATE_ON_STARTUP=1 — running update before spawning roles")
            try:
                subprocess.run(
                    [ZODOO_PYTHON, UPDATE_PY],
                    check=True,
                    cwd="/opt/src",
                )
            except subprocess.CalledProcessError as ex:
                _log(
                    f"update failed (rc={ex.returncode}) — serving error page"
                )
                _serve_error_page()
                return

        # A fresh container always starts web slot a: route the proxy there,
        # a slot-b offset left over from a handover before the restart would
        # point it at a port nobody listens on.
        if PROXY_EXCHANGE_DIR.exists():
            try:
                _write_port_offset(0)
            except OSError as e:
                _log(f"  ▸ could not reset {PORT_OFFSET_FILE}: {e}")

        threading.Thread(target=self._socket_server, daemon=True).start()
        _prepare_shared()
        # Phase 0 (asset pre-generation) runs in a background thread so
        # the roles can spawn in parallel — pregen is an isolated odoo-
        # shell subprocess with its own cr.commit(), so a worker that
        # asks for a bundle before pregen commits just generates the
        # bundle itself ad-hoc; pregen's commit then becomes a no-op
        # (same content already present). Net effect: ~20 s shaved off
        # restart time without losing the eventual asset-commit
        # guarantee.
        threading.Thread(target=_pregenerate, daemon=True).start()
        self.start_enabled()
        try:
            self.supervise_loop()
        finally:
            self.shutdown_all()
            try:
                if os.path.exists(SOCKET_PATH):
                    os.unlink(SOCKET_PATH)
            except OSError:
                pass
        _log("exit")


class _ErrorPageHandler(SimpleHTTPRequestHandler):
    def list_directory(self, path):
        self.send_error(403, "Directory listing not allowed")
        return None

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self.path = "/index.html"
        return super().do_GET()


def _serve_error_page():
    PORT = 8069
    os.chdir("/var/www/html")
    with HTTPServer(("", PORT), _ErrorPageHandler) as httpd:
        _log(f"construction-site on port {PORT}")
        httpd.serve_forever()


def _prepare_shared():
    _log("rendering shared odoo config (prepare_run_shared)")
    try:
        subprocess.run(
            [ZODOO_PYTHON, "-c", PREPARE_SHARED_CMD],
            check=True,
            cwd="/opt/src",
        )
    except subprocess.CalledProcessError as ex:
        _log(f"prepare_run_shared failed (rc={ex.returncode})")
        raise


def _pregenerate():
    """Phase 0: asset pre-generation in an isolated odoo-shell subprocess.

    Called from a daemon thread in Supervisor.run(), so it runs in
    PARALLEL with the role spawns. Trade-off: race between this shell
    process and the first /web request is possible but harmless —
    workers will generate the bundle on demand if it isn't yet in the
    DB; pregen's later commit either matches (no-op) or supersedes
    (`ir.attachment` rows are content-addressed by hash). Always runs
    when the web role is enabled. Best-effort: failures here NEVER
    block roles — the supervisor doesn't wait on this thread.
    """
    # Mirror the same enable check that start_enabled uses, so we don't
    # diverge: RUN_ODOO_WEB defaults to "1" (web role is on unless
    # explicitly turned off), so a non-set env var still means "yes".
    web_role = ROLES.get("web")
    if not (web_role and _is_role_enabled(web_role)):
        return
    _log("phase 0 ▸ asset pre-generation (parallel, single web-shell)")
    try:
        subprocess.run(
            [ZODOO_PYTHON, "-c", PREGENERATE_CMD],
            check=False,
            cwd="/opt/src",
        )
    except Exception as ex:
        _log(f"pregenerate failed (non-fatal, continuing): {ex}")


# ---------------------------------------------------------------------
# Client mode
# ---------------------------------------------------------------------


def _client(argv):
    if not argv:
        argv = ["status"]
    cmd = " ".join(argv)
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(SOCKET_PATH)
    except (FileNotFoundError, ConnectionRefusedError) as ex:
        print(
            f"supervisor not reachable at {SOCKET_PATH}: {ex}", file=sys.stderr
        )
        return 2
    try:
        sock.sendall(cmd.encode("utf-8"))
        resp = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            resp += chunk
    finally:
        sock.close()
    try:
        data = json.loads(resp.decode("utf-8").strip() or "{}")
    except json.JSONDecodeError:
        print(resp.decode("utf-8", "replace"))
        return 1
    if not data.get("ok"):
        print(f"error: {data.get('error', 'unknown')}", file=sys.stderr)
        return 1
    if argv[0] == "status":
        handover = data.get("handover") or {}
        if handover:
            print(
                f"web slot {handover['web_slot']} (port {handover['web_port']})"
            )
        for key in ("standby", "retiring"):
            r = handover.get(key)
            if r:
                print(f"{key:<12} {r['name']:<8} pid={r.get('pid')}")
        for r in data.get("roles", []):
            state = "running" if r["alive"] else "stopped"
            if r["want_running"]:
                want = "wanted"
            elif r.get("gate_pending"):
                want = "gate-pending"
            else:
                want = "disabled"
            print(f"{r['name']:<12} {state:<8} {want:<12} pid={r.get('pid')}")
    else:
        print(data.get("msg", "ok"))
    return 0


def _daemon_already_running():
    """True when another supervisor is listening on the control socket.

    A stale socket file from a killed container is not "running": connect()
    then fails with ECONNREFUSED and we go on to replace it.
    """
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(2.0)
        sock.connect(SOCKET_PATH)
        sock.close()
        return True
    except OSError:
        return False


def main():
    argv = sys.argv[1:]
    if argv:
        if argv[0] in CLIENT_VERBS:
            sys.exit(_client(argv))
        # Anything else used to fall through into daemon mode — so a
        # harmless-looking `supervisor.py --help` inside a running container
        # started a SECOND supervisor, whose startup runs kill_odoo() and
        # therefore killed the live web workers.
        print(
            f"usage: supervisor.py [{' | '.join(CLIENT_VERBS)}] [<role>]\n"
            f"       supervisor.py            # daemon mode (PID 1 only)",
            file=sys.stderr,
        )
        sys.exit(2)
    # Daemon mode. Refuse to start a second one: its startup kills the odoo
    # processes of the one that is already running.
    if _daemon_already_running():
        print(
            f"supervisor already running (socket {SOCKET_PATH} answers) — "
            f"refusing to start a second daemon",
            file=sys.stderr,
        )
        sys.exit(3)
    Path(SOCKET_PATH).parent.mkdir(parents=True, exist_ok=True)
    Supervisor().run()


if __name__ == "__main__":
    main()
