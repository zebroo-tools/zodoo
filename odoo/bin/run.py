import os

from tools import (
    exec_odoo,
    is_odoo_cronjob,
    is_odoo_queuejob,
    prepare_run,
    prepare_run_role,
)
from tools import set_proxy_update_modules
from tools import set_warmup_in_progress, signal_warmup_done
from tools import web_slot_port_args

# Gate external traffic at the bundled nginx proxy as the *very first*
# thing we do: prepare_run() + pregenerate can together take 30–60 s,
# during which Odoo isn't listening yet — without an early sentinel the
# proxy proxies into a dead backend and serves the static-404 fallback
# (403) to real clients. No-op when the proxy_exchange volume isn't
# mounted (standalone/AWS deployments) and for cron/queuejob roles or
# DEVMODE (no warmup loop will run; supervisor already skipped the
# initial touch — keep this consistent).
# Only DEVMODE (Odoo's own dev flag) opts out of the warmup gate.
# ZODOO_DEVMODE controls the zodoo CLI's git-branch tracking and is
# unrelated to how Odoo itself runs.
_DEVMODE = os.getenv("DEVMODE") == "1"
# A standby web process (web handover, see supervisor.py) starts while the
# old one still serves the traffic: it must not gate the proxy.
_STANDBY = os.getenv("ZODOO_WEB_STANDBY") == "1"
if (
    not is_odoo_cronjob
    and not is_odoo_queuejob
    and not _DEVMODE
    and not _STANDBY
):
    set_warmup_in_progress()

try:
    import importlib.metadata as _md  # py >= 3.8
except ImportError:
    try:
        import importlib_metadata as _md  # py 3.7 backport (if installed)
    except ImportError:
        _md = None

if _md is None:
    _zodoo_version = "unknown"
else:
    try:
        _zodoo_version = _md.version("zodoo")
    except Exception:
        _zodoo_version = "unknown"
print(f"Starting up odoo (zodoo {_zodoo_version})")
# Legacy v11/v13 entrypoint: each role container runs run.py directly,
# so we must do the full prepare (config rendering + role-specific
# fixups). With the v14+ supervisor those two halves are split across
# prepare_run_shared (once, by the supervisor) and prepare_run_role
# (per spawned role). The supervisor marks its children with ZODOO_ROLE;
# running the shared half again in every role made the three roles
# rewrite the same config files concurrently, so one of them sporadically
# crashed at startup (KeyError: 'options') and respawned a second later.
if os.getenv("ZODOO_ROLE"):
    prepare_run_role()
else:
    prepare_run()

TOUCH_URL = not is_odoo_cronjob and not is_odoo_queuejob
if _DEVMODE:
    TOUCH_URL = False

# info, nicht debug: __after_compose.py schreibt in die odoo.conf schon
# "log_level = info" als Default (dort Zeile 197) - der hier gesetzte
# Kommandozeilenschalter ueberschreibt die Konfigurationsdatei aber, sodass
# faktisch jede Instanz auf debug lief. Wer die Datei ansah, sah "info" oder
# sogar "error" und wunderte sich; sichtbar war es nur an der Prozessliste.
# Debug-Logs sammelt alloy/Loki mit ein: auf hosting.zebroo.de waren das
# rund 4000 Logzeilen pro Minute, nach der Umstellung 180.
LEVEL = os.getenv("ODOO_LOG_LEVEL", "info")

if not _STANDBY:
    set_proxy_update_modules(False)

# Web handover slot b: same config, ports + ZODOO_WEB_PORT_OFFSET. Also
# points the warmup (_touch) at the slot's own port.
SLOT_ARGS = (
    web_slot_port_args()
    if not is_odoo_cronjob and not is_odoo_queuejob
    else []
)

# Asset pre-generation moved to supervisor._pregenerate() (Phase 0) — it
# runs there once in an isolated odoo-shell subprocess BEFORE any role
# spawns, so no cron/queuejob worker races the asset write. The web
# role itself no longer pre-generates; the first real HTTP request
# picks up the bundles that are already committed to the DB.

# If we won't actually run the warmup loop (DEVMODE / cron / queuejob),
# signal warmup-done immediately so the supervisor's gate doesn't hang
# for ODOO_WARMUP_GATE_TIMEOUT_S waiting for a signal that never comes.
# Also clears the early proxy-gate sentinel (set above for web role).
if not TOUCH_URL:
    signal_warmup_done()

# Odoo haengt --log-handler an das log_handler aus der Konfigurationsdatei
# an, statt es zu ersetzen. Die config_webserver-Vorlagen setzen dort
# "werkzeug:DEBUG"; ohne eigenen werkzeug-Eintrag hier landete trotz
# ODOO_LOG_LEVEL=warn jeder HTTP-Request als INFO-Zeile im Loki (3DM:
# 1,2 Mio Zeilen am Tag). Spaetere Eintraege gewinnen.
exec_odoo(
    None,
    f"--log-level={LEVEL}",
    f"--log-handler=:{LEVEL.upper()}",
    f"--log-handler=werkzeug:{LEVEL.upper()}",
    *SLOT_ARGS,
    touch_url=TOUCH_URL,
)
