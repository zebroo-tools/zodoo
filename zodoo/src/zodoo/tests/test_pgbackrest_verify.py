"""Tests der Rueckspielprobe (`odoo pgbackrest verify`).

Die Probe ist die einzige Pruefung, die etwas ueber den INHALT der Sicherungen
sagt. Entsprechend ist hier zweierlei wichtig, und das eine ist nicht das
offensichtliche:

* dass sie erkennt, wenn etwas nicht stimmt - und den richtigen Grund nennt,
* dass sie die PRODUKTION nicht anfasst. Eine Rueckspielprobe, die im Zweifel
  das Datenverzeichnis der laufenden Instanz ueberschreibt, waere schlimmer
  als gar keine Probe.
"""

import json
import re
from unittest import mock

import pytest

from zodoo import lib_pgbackrest as lp


class FakeConfig:
    project_name = "kunde"
    pgbr_stanza = None
    HOST_RUN_DIR = "/tmp/run-kunde"


COMPOSE = {
    "services": {
        "pgbackrest": {
            "image": "kunde-pgbackrest",
            "volumes": [
                {
                    "source": "kunde_odoo_postgres_volume",
                    "target": "/var/lib/postgresql/data",
                    "type": "volume",
                },
                {
                    "source": "kunde_pgbackrest_data",
                    "target": "/var/lib/pgbackrest",
                    "type": "volume",
                },
            ],
        },
        "postgres": {
            "image": "kunde-postgres",
            "volumes": [
                {
                    "source": "kunde_odoo_postgres_volume",
                    "target": "/var/lib/postgresql/data",
                    "type": "volume",
                },
            ],
        },
    }
}


# Die kurze Schreibweise - so liefert es manche compose-Version.
COMPOSE_KURZ = {
    "services": {
        "pgbackrest": {
            "image": "kunde-pgbackrest",
            "volumes": [
                "odoo_postgres_volume:/var/lib/postgresql/data",
                "pgbackrest_data:/var/lib/pgbackrest",
            ],
        },
        "postgres": {"image": "kunde-postgres", "volumes": []},
    }
}


@pytest.fixture
def compose(monkeypatch):
    monkeypatch.setattr(lp, "_compose_config", lambda config: COMPOSE)
    monkeypatch.setattr(lp, "_verify_repo_is_local", lambda config: True)
    monkeypatch.setattr(lp, "_repo_volume_from_container", lambda config: None)
    return COMPOSE


# --------------------------------------------------------------------------- #
# Die Sicherheitseigenschaft                                                   #
# --------------------------------------------------------------------------- #


def test_the_live_data_volume_is_never_mounted(compose):
    """Das Datenvolume des Projekts darf in der Probe NICHT vorkommen.

    Nicht "wir schreiben da nichts hinein", sondern: es ist nicht erreichbar.
    Was nicht eingehaengt ist, kann auch ein Fehler in diesem Code nicht
    ueberschreiben.
    """
    mounts = lp._verify_mounts(FakeConfig())
    assert not any("odoo_postgres_volume" in m for m in mounts), mounts


def test_the_repository_is_mounted_read_only(compose):
    """Eine Probe hat im Bestand nichts zu schreiben."""
    mounts = lp._verify_mounts(FakeConfig())
    repo = [m for m in mounts if "/var/lib/pgbackrest" in m]
    assert repo, mounts
    for m in repo:
        assert m.endswith(":ro"), m


def test_the_projects_own_config_is_mounted(compose):
    """Repo-Adresse, Zertifikat und Passphrase kommen aus dem Projekt.

    Sonst muesste die Probe dieselben Angaben ein zweites Mal fuehren - und
    zwei Wahrheiten ueber dieselbe Sache laufen frueher oder spaeter
    auseinander.
    """
    mounts = lp._verify_mounts(FakeConfig())
    assert any(
        m.endswith("/pgbackrest:/etc/pgbackrest:ro") for m in mounts
    ), mounts


def test_the_scratch_volume_lands_where_postgres_expects_its_data(compose):
    """Der Wegwerf-Pfad ist derselbe wie in der echten Instanz.

    Genau deshalb passt die Projektkonfiguration unveraendert: pg1-path zeigt
    auf einen Pfad IM Container, und darunter liegt hier ein anderes Volume.
    """
    assert lp.VERIFY_PGDATA == "/var/lib/postgresql/data/pgdata"


# --------------------------------------------------------------------------- #
# leer oder unlesbar - der Unterschied, der die Suche lenkt                    #
# --------------------------------------------------------------------------- #


def _info(monkeypatch, payload):
    monkeypatch.setattr(
        lp,
        "_docker",
        lambda *a, **kw: mock.Mock(stdout=json.dumps(payload), returncode=0),
    )


def test_an_unreadable_repository_is_not_reported_as_empty(monkeypatch):
    """Falsche Passphrase sieht aus wie "keine Sicherung" - ist es aber nicht.

    pgbackrest kann das Manifest nicht entschluesseln und meldet null
    Sicherungen. Wer das "noch nie gesichert" nennt, schickt den Suchenden zur
    Instanz, obwohl der Fehler beim Schluessel liegt.
    """
    _info(
        monkeypatch,
        [{"status": {"code": 99, "message": "other"}, "backup": []}],
    )
    with pytest.raises(lp.VerifyFailed) as ex:
        lp._verify_latest_backup(FakeConfig(), "kunde", "img", [])
    assert "nicht lesbar" in str(ex.value)
    assert "Passphrase" in str(ex.value)


def test_a_genuinely_empty_stanza_says_so(monkeypatch):
    _info(
        monkeypatch,
        [{"status": {"code": 2, "message": "no valid backups"}, "backup": []}],
    )
    with pytest.raises(lp.VerifyFailed) as ex:
        lp._verify_latest_backup(FakeConfig(), "kunde", "img", [])
    assert "nie gesichert" in str(ex.value)


def test_an_unknown_stanza_says_so(monkeypatch):
    _info(monkeypatch, [])
    with pytest.raises(lp.VerifyFailed) as ex:
        lp._verify_latest_backup(FakeConfig(), "kunde", "img", [])
    assert "kennt die Stanza" in str(ex.value)


def test_the_newest_backup_is_the_one_that_gets_tested(monkeypatch):
    """Die juengste, nicht irgendeine - sonst prueft man alte Bestaende."""
    _info(
        monkeypatch,
        [
            {
                "status": {"code": 0},
                "backup": [
                    {"label": "alt"},
                    {"label": "mittel"},
                    {"label": "neu"},
                ],
            }
        ],
    )
    assert (
        lp._verify_latest_backup(FakeConfig(), "kunde", "img", [])[0] == "neu"
    )


# --------------------------------------------------------------------------- #
# Postgres-Hauptversion: aus dem Repository lesen, Abbild danach waehlen       #
# --------------------------------------------------------------------------- #


def test_the_major_version_comes_from_the_repository(monkeypatch):
    """Sie steht in der Sicherung - sie muss nicht mitgefuehrt werden."""
    _info(
        monkeypatch,
        [
            {
                "status": {"code": 0},
                "db": [{"id": 1, "version": "16"}],
                "backup": [{"label": "neu", "database": {"id": 1}}],
            }
        ],
    )
    assert lp._verify_latest_backup(FakeConfig(), "kunde", "img", []) == (
        "neu",
        "16",
        None,
    )


def test_after_a_major_upgrade_the_backups_own_version_wins(monkeypatch):
    """Nicht die neueste db, sondern die der geprueften Sicherung.

    Nach einem Major-Upgrade stehen mehrere Eintraege in db. Wer den letzten
    nimmt, faehrt eine alte Sicherung unter der neuen Version hoch - und die
    faellt durch, obwohl sie in Ordnung ist.
    """
    _info(
        monkeypatch,
        [
            {
                "status": {"code": 0},
                "db": [{"id": 1, "version": "16"}, {"id": 2, "version": "17"}],
                "backup": [{"label": "vor_upgrade", "database": {"id": 1}}],
            }
        ],
    )
    assert lp._verify_latest_backup(FakeConfig(), "kunde", "img", []) == (
        "vor_upgrade",
        "16",
        None,
    )


def test_without_a_version_map_the_single_image_is_used():
    """Eine Instanz prueft sich selbst - dort laeuft die passende Version."""
    umgebung = {"postgres_image": "projekt-postgres"}
    assert lp._verify_pg_image(umgebung, "16", "kunde") == "projekt-postgres"


def test_the_image_matching_the_backups_version_is_chosen():
    umgebung = {
        "postgres_image": "pgbr-bench:pg17",
        "postgres_images": {"16": "pgbr-bench:pg16", "17": "pgbr-bench:pg17"},
    }
    assert lp._verify_pg_image(umgebung, "16", "kunde") == "pgbr-bench:pg16"
    assert lp._verify_pg_image(umgebung, "17", "kunde") == "pgbr-bench:pg17"


def test_a_missing_image_fails_loudly_instead_of_using_the_wrong_one():
    """Lieber ungeprueft als scheinbar geprueft.

    Ein Rueckfall auf ein Abbild der falschen Hauptversion erzeugt eine
    Meldung ueber inkompatible Datenbankdateien - die sieht wie ein Schaden
    an der Sicherung aus und schickt den Suchenden zur falschen Stelle.
    """
    umgebung = {
        "postgres_image": "pgbr-bench:pg17",
        "postgres_images": {"17": "pgbr-bench:pg17"},
    }
    with pytest.raises(lp.VerifyFailed) as ex:
        lp._verify_pg_image(umgebung, "16", "kunde")
    assert "PostgreSQL 16" in str(ex.value)
    assert "kein Pruefabbild" in str(ex.value)
    # Der Weg heraus gehoert in die Meldung, nicht in den Kopf des Lesers.
    assert "postgres_images" in str(ex.value)


# --------------------------------------------------------------------------- #
# Mindestwerte aus pg_control                                                  #
# --------------------------------------------------------------------------- #


PG_CONTROL = """
pg_control version number:            1300
Database cluster state:               shut down in recovery
Current max_connections setting:      2000
Current max_worker_processes setting: 8
Current max_wal_senders setting:      10
Current max_prepared_xacts setting:   0
Current max_locks_per_xact setting:   64
Maximum data alignment:               8
"""


def test_the_source_settings_are_read_not_guessed(monkeypatch):
    """Diese Werte stehen NICHT in der zurueckgespielten postgresql.conf.

    zodoo reicht sie als Startparameter (-c) an Postgres; in pg_control stehen
    sie aber immer. Ohne sie bricht die Wiederherstellung ab mit
    "recovery aborted because of insufficient parameter settings".
    """
    monkeypatch.setattr(
        lp,
        "_docker",
        lambda *a, **kw: mock.Mock(stdout=PG_CONTROL, returncode=0),
    )
    werte = lp._verify_minimums("img", "vol", [])
    assert werte["max_connections"] == "2000"
    assert werte["max_worker_processes"] == "8"
    assert werte["max_locks_per_transaction"] == "64"
    # Nichts Fremdes einsammeln - "Maximum data alignment" ist kein Parameter.
    assert set(werte) == set(lp.VERIFY_MINIMUMS.values())


def test_unreadable_pg_control_yields_no_settings(monkeypatch):
    monkeypatch.setattr(
        lp, "_docker", lambda *a, **kw: mock.Mock(stdout="", returncode=1)
    )
    assert lp._verify_minimums("img", "vol", []) == {}


# --------------------------------------------------------------------------- #
# Die Frage geht an Nutzdaten                                                  #
# --------------------------------------------------------------------------- #


def test_a_cluster_without_user_tables_does_not_pass(monkeypatch):
    """Lesbar, aber leer, ist kein bestandener Nachweis.

    Sonst wuerde eine versehentlich leere Sicherung als "geprueft" gelten -
    genau der Fall, den diese Probe finden soll.
    """
    antworten = ["meinedb", ""]
    monkeypatch.setattr(
        lp,
        "_verify_query",
        lambda *a, **kw: mock.Mock(stdout=antworten.pop(0), returncode=0),
    )
    with pytest.raises(lp.VerifyFailed) as ex:
        lp._verify_read_user_data("c")
    assert "keine einzige Nutztabelle" in str(ex.value)


def test_a_read_error_on_user_data_fails_the_probe(monkeypatch):
    """Hochgefahren ist nicht bestanden - es muss auch lesbar sein."""
    antworten = [
        mock.Mock(stdout="meinedb", returncode=0),
        mock.Mock(stdout="public.grosse_tabelle", returncode=0),
        mock.Mock(stdout="", stderr="invalid page in block 42", returncode=1),
    ]
    monkeypatch.setattr(lp, "_verify_query", lambda *a, **kw: antworten.pop(0))
    with pytest.raises(lp.VerifyFailed) as ex:
        lp._verify_read_user_data("c")
    assert "invalid page" in str(ex.value)


def test_the_largest_user_table_is_the_one_read(monkeypatch):
    antworten = [
        mock.Mock(stdout="meinedb", returncode=0),
        mock.Mock(stdout="public.grosse_tabelle", returncode=0),
        mock.Mock(stdout="70000", returncode=0),
    ]
    monkeypatch.setattr(lp, "_verify_query", lambda *a, **kw: antworten.pop(0))
    assert lp._verify_read_user_data("c") == {
        "database": "meinedb",
        "table": "public.grosse_tabelle",
        "rows": 70000,
    }


# --------------------------------------------------------------------------- #
# Das Ergebnis                                                                 #
# --------------------------------------------------------------------------- #


def test_a_failure_is_reported_not_raised(monkeypatch, compose):
    """Ein Fehlschlag ist ein ERGEBNIS, kein Absturz.

    Der Prueflauf soll auch dann eine Datei hinterlassen, wenn es schiefging -
    sonst sieht die Ueberwachung "keine Probe gelaufen" statt "Probe
    gescheitert", und das sind sehr verschiedene Nachrichten.
    """
    monkeypatch.setattr(
        lp,
        "_verify_images",
        mock.Mock(side_effect=lp.VerifyFailed("kein pgbackrest im Projekt")),
    )
    monkeypatch.setattr(lp, "_verify_cleanup", lambda *a: None)
    erg = lp.run_verify(FakeConfig())
    assert erg["result"] == "failed"
    assert "kein pgbackrest" in erg["error"]
    assert erg["area"] == "kunde"
    assert "seconds" in erg and "checked_at" in erg


def test_cleanup_runs_even_when_the_probe_blows_up(monkeypatch, compose):
    """Kein Wegwerf-Volume darf liegenbleiben - sonst laeuft die Platte voll.

    Geprueft wird der Fall, in dem waehrend der Probe etwas explodiert,
    NACHDEM Container und Volume angelegt wurden. Scheitert schon das
    Zusammenstellen der Umgebung, gibt es nichts aufzuraeumen - dann darf und
    soll nichts passieren.
    """
    aufgeraeumt = []
    monkeypatch.setattr(
        lp,
        "_verify_latest_backup",
        mock.Mock(side_effect=RuntimeError("boom")),
    )
    monkeypatch.setattr(
        lp, "_verify_cleanup", lambda c, v: aufgeraeumt.append((c, v))
    )
    erg = lp.run_verify(FakeConfig())
    assert erg["result"] == "failed"
    assert "boom" in erg["error"]
    assert len(aufgeraeumt) == 1
    container, volume = aufgeraeumt[0]
    assert container.startswith("verify-")
    assert volume.startswith("verify_")


def test_nothing_is_cleaned_up_when_nothing_was_created(monkeypatch, compose):
    """Scheitert schon die Umgebung, wird kein Aufraeumen vorgetaeuscht."""
    aufgeraeumt = []
    monkeypatch.setattr(
        lp,
        "_verify_images",
        mock.Mock(side_effect=lp.VerifyFailed("kein pgbackrest im Projekt")),
    )
    monkeypatch.setattr(
        lp, "_verify_cleanup", lambda c, v: aufgeraeumt.append((c, v))
    )
    erg = lp.run_verify(FakeConfig())
    assert erg["result"] == "failed"
    assert "kein pgbackrest" in erg["error"]
    assert aufgeraeumt == []


def test_the_stanza_can_be_overridden(monkeypatch, compose):
    """Der Pruefstand prueft fremde Bereiche, nicht seinen eigenen."""
    monkeypatch.setattr(
        lp, "_verify_images", mock.Mock(side_effect=lp.VerifyFailed("x"))
    )
    monkeypatch.setattr(lp, "_verify_cleanup", lambda *a: None)
    assert lp.run_verify(FakeConfig(), stanza="fremder-kunde")["area"] == (
        "fremder-kunde"
    )


# --------------------------------------------------------------------------- #
# Abbilder                                                                     #
# --------------------------------------------------------------------------- #


def test_explicit_image_names_are_used(compose):
    assert lp._verify_images(FakeConfig()) == (
        "kunde-pgbackrest",
        "kunde-postgres",
    )


def test_built_services_fall_back_to_composes_own_naming(monkeypatch):
    """Gebaute Dienste haben in `compose config` kein `image`.

    Ohne diesen Rueckfall landet ein None in der docker-Zeile und der Fehler
    zeigt sich erst tief in subprocess - weit weg von der Ursache.
    """
    monkeypatch.setattr(
        lp,
        "_compose_config",
        lambda config: {
            "services": {
                "pgbackrest": {"build": {}},
                "postgres": {"build": {}},
            }
        },
    )
    assert lp._verify_images(FakeConfig()) == (
        "kunde-pgbackrest",
        "kunde-postgres",
    )


def test_a_project_without_the_services_says_which_are_missing(monkeypatch):
    monkeypatch.setattr(
        lp, "_compose_config", lambda config: {"services": {"postgres": {}}}
    )
    with pytest.raises(lp.VerifyFailed) as ex:
        lp._verify_images(FakeConfig())
    assert "pgbackrest" in str(ex.value)


# --------------------------------------------------------------------------- #
# Die beiden Schreibweisen von compose                                         #
# --------------------------------------------------------------------------- #


def test_the_short_volume_notation_is_understood_too(monkeypatch):
    """`compose config` liefert je nach Version Abbildung oder "quelle:ziel".

    Wer nur eine Form kennt, findet auf der anderen Maschine das Repository
    nicht - und pgbackrest meldet dann "missing stanza path", was nach einem
    kaputten Bestand aussieht statt nach einer fehlenden Einhaengung.
    """
    monkeypatch.setattr(lp, "_compose_config", lambda config: COMPOSE_KURZ)
    monkeypatch.setattr(lp, "_verify_repo_is_local", lambda config: True)
    monkeypatch.setattr(lp, "_repo_volume_from_container", lambda config: None)
    mounts = lp._verify_mounts(FakeConfig())
    assert any(
        m == "kunde_pgbackrest_data:/var/lib/pgbackrest:ro" for m in mounts
    ), mounts
    assert not any("odoo_postgres_volume" in m for m in mounts), mounts


def test_a_local_repository_without_its_volume_fails_clearly(monkeypatch):
    """Fehlende Einhaengung wird benannt, statt sie pgbackrest melden zu lassen."""
    monkeypatch.setattr(
        lp,
        "_compose_config",
        lambda config: {"services": {"pgbackrest": {"volumes": []}}},
    )
    monkeypatch.setattr(lp, "_verify_repo_is_local", lambda config: True)
    monkeypatch.setattr(lp, "_repo_volume_from_container", lambda config: None)
    with pytest.raises(lp.VerifyFailed) as ex:
        lp._verify_mounts(FakeConfig())
    assert "Volume" in str(ex.value)


def test_a_remote_repository_needs_no_volume(monkeypatch):
    """Liegt der Bestand auf dem Backup-Server, gibt es hier nichts einzuhaengen."""
    monkeypatch.setattr(
        lp,
        "_compose_config",
        lambda config: {"services": {"pgbackrest": {"volumes": []}}},
    )
    monkeypatch.setattr(lp, "_verify_repo_is_local", lambda config: False)
    monkeypatch.setattr(lp, "_repo_volume_from_container", lambda config: None)
    assert lp._verify_mounts(FakeConfig()) == [
        "/tmp/run-kunde/pgbackrest:/etc/pgbackrest:ro"
    ]


def test_a_missing_stanza_is_not_called_unreadable(monkeypatch):
    """Status 1 heisst: Bestand da, dieser Bereich nicht. Andere Suche."""
    _info(
        monkeypatch,
        [
            {
                "status": {"code": 1, "message": "missing stanza path"},
                "backup": [],
            }
        ],
    )
    with pytest.raises(lp.VerifyFailed) as ex:
        lp._verify_latest_backup(FakeConfig(), "kunde", "img", [])
    assert "keinen Bereich" in str(ex.value)
    assert "Passphrase" not in str(ex.value)


def test_the_local_repo_detection_reads_the_projects_config(tmp_path):
    """repo1-path = hier, repo1-host = anderswo."""

    class C:
        project_name = "kunde"
        pgbr_stanza = None
        HOST_RUN_DIR = str(tmp_path)

    d = tmp_path / "pgbackrest"
    d.mkdir()
    conf = d / "pgbackrest.conf"

    conf.write_text("[global]\nrepo1-path=/var/lib/pgbackrest\n")
    assert lp._verify_repo_is_local(C()) is True

    conf.write_text("[global]\nrepo1-host=db.backup.zebroo.de\n")
    assert lp._verify_repo_is_local(C()) is False


# --------------------------------------------------------------------------- #
# Der wirkliche Name des Repository-Volumes                                    #
# --------------------------------------------------------------------------- #


def test_a_named_volume_gets_the_project_prefix(monkeypatch):
    """compose nennt 'pgbackrest_data', angelegt wird 'kunde_pgbackrest_data'.

    Der kurze Name an `docker run` gibt KEINEN Fehler - er erzeugt ein frisches
    leeres Volume. Die Probe meldet dann 'missing stanza path', als waere der
    Bestand kaputt. Genau diese falsche Faehrte verhindert dieser Test.
    """
    monkeypatch.setattr(lp, "_repo_volume_from_container", lambda config: None)
    sidecar = {
        "volumes": [
            {"source": "pgbackrest_data", "target": "/var/lib/pgbackrest"}
        ]
    }
    assert lp._repo_volume(FakeConfig(), sidecar) == "kunde_pgbackrest_data"


def test_a_path_mount_is_used_unchanged(monkeypatch):
    """Ein Pfad aus dem Dateisystem bekommt kein Projekt davor."""
    monkeypatch.setattr(lp, "_repo_volume_from_container", lambda config: None)
    sidecar = {
        "volumes": [{"source": "/srv/repo", "target": "/var/lib/pgbackrest"}]
    }
    assert lp._repo_volume(FakeConfig(), sidecar) == "/srv/repo"


def test_the_running_container_wins_over_the_derived_name(monkeypatch):
    """Was tatsaechlich eingehaengt ist, schlaegt jede Herleitung."""
    monkeypatch.setattr(
        lp, "_repo_volume_from_container", lambda config: "ganz_anders"
    )
    sidecar = {
        "volumes": [
            {"source": "pgbackrest_data", "target": "/var/lib/pgbackrest"}
        ]
    }
    assert lp._repo_volume(FakeConfig(), sidecar) == "ganz_anders"


def test_an_already_prefixed_name_is_not_prefixed_twice(monkeypatch):
    """Manche compose-Version nennt den Namen schon mit Projekt.

    Zweimal davor waere ein Volume, das es nicht gibt - und das faellt wieder
    nur als "leerer Bestand" auf, also als falsche Faehrte.
    """
    monkeypatch.setattr(lp, "_repo_volume_from_container", lambda config: None)
    sidecar = {
        "volumes": [
            {
                "source": "kunde_pgbackrest_data",
                "target": "/var/lib/pgbackrest",
            }
        ]
    }
    assert lp._repo_volume(FakeConfig(), sidecar) == "kunde_pgbackrest_data"


# --------------------------------------------------------------------------- #
# Der Pruefstand: dieselbe Probe, fremde Bereiche                              #
# --------------------------------------------------------------------------- #


BENCH = {
    "repo_host": "db.backup.zebroo.de",
    "repo_port": 443,
    "cipher_type": "aes-256-cbc",
    "cipher_pass": "geheim",
    "cert_dir": "/etc/pgbr-pruefstand/cert",
    "pgbackrest_image": "pgbr-pruefstand:2.59.1",
    "bench": "pgbr-pruefstand",
    "stanzas": {"kunde-a": {}, "kunde-b": {"cipher_pass": "anders"}},
}


def test_the_bench_config_reaches_the_repository_over_tls():
    text = lp.bench_conf_text(BENCH, "kunde-a")
    assert "repo1-host=db.backup.zebroo.de" in text
    assert "repo1-host-type=tls" in text
    assert "repo1-host-port=443" in text
    assert "repo1-cipher-pass=geheim" in text


def test_the_bench_restores_to_the_same_path_as_a_real_instance():
    """Derselbe Pfad wie in der echten Instanz - daran haengt archive-get.

    Zeigte pg1-path woandershin als dorthin, wo Postgres seine Daten sieht,
    scheitert jedes Nachladen von WAL waehrend der Wiederherstellung.
    """
    text = lp.bench_conf_text(BENCH, "kunde-a")
    assert f"pg1-path={lp.VERIFY_PGDATA}" in text
    assert "[kunde-a]" in text


def test_the_bench_writes_no_repo_path():
    """Der Bestand liegt anderswo - ein repo1-path waere schlicht falsch."""
    text = lp.bench_conf_text(BENCH, "kunde-a")
    assert "repo1-path" not in text


def test_a_stanza_can_carry_its_own_passphrase(monkeypatch, tmp_path):
    """Jeder Kunde hat eine eigene Passphrase - eine gemeinsame gibt es nicht."""
    gesehen = {}
    monkeypatch.setattr(
        lp, "_probe", lambda umgebung, stanza: {"result": "passed"}
    )
    monkeypatch.setattr(
        lp,
        "_bench_environment",
        lambda bench, stanza, ordner: gesehen.setdefault(stanza, bench) and {},
    )
    for b in ("kunde-a", "kunde-b"):
        lp.run_verify_bench(BENCH, b)
    assert gesehen["kunde-a"]["cipher_pass"] == "geheim"
    assert gesehen["kunde-b"]["cipher_pass"] == "anders"


def test_the_bench_config_must_be_complete(tmp_path):
    """Fehlt etwas, wird es benannt - nicht erst von pgbackrest gemeldet."""
    with pytest.raises(lp.VerifyFailed) as ex:
        lp._bench_environment({"repo_host": "x"}, "kunde-a", str(tmp_path))
    assert "cert_dir" in str(ex.value)
    assert "pgbackrest_image" in str(ex.value)


def test_a_missing_certificate_is_named(tmp_path, monkeypatch):
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    bench = dict(BENCH, cert_dir=str(tmp_path / "gibtsnicht"))
    with pytest.raises(lp.VerifyFailed) as ex:
        lp._bench_environment(bench, "kunde-a", str(tmp_path))
    assert "Zertifikat" in str(ex.value)


def test_the_bench_environment_carries_the_user_and_one_image(
    tmp_path, monkeypatch
):
    """Ein Abbild fuer beide Rollen, und ein Benutzer statt gosu.

    Im Pruefstand-Abbild (auf postgres:17 aufgesetzt) gibt es kein gosu - die
    Kennung wird direkt gesetzt, und sie ist dieselbe wie die von postgres.
    """
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    cert = tmp_path / "cert"
    cert.mkdir()
    for f in ("ca.crt", "client.crt", "client.key"):
        (cert / f).write_text("x")
    bench = dict(BENCH, cert_dir=str(cert))
    arbeit = tmp_path / "arbeit"
    arbeit.mkdir()

    u = lp._bench_environment(bench, "kunde-a", str(arbeit))
    assert u["run_user"] == "999:999"
    assert (
        u["pgbackrest_image"]
        == u["postgres_image"]
        == "pgbr-pruefstand:2.59.1"
    )
    assert u["mounts"] == [f"{arbeit}:/etc/pgbackrest:ro"]
    assert u["bench"] == "pgbr-pruefstand"
    # Die Passphrase steht in der Datei - sie darf nicht fuer alle lesbar sein.
    import stat

    modus = stat.S_IMODE((arbeit / "pgbackrest.conf").stat().st_mode)
    assert modus == 0o600, oct(modus)


def test_the_bench_never_mounts_a_data_volume(tmp_path, monkeypatch):
    """Der Pruefstand kennt keine laufende Instanz - und haengt auch keine ein."""
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    cert = tmp_path / "cert"
    cert.mkdir()
    for f in ("ca.crt", "client.crt", "client.key"):
        (cert / f).write_text("x")
    arbeit = tmp_path / "arbeit2"
    arbeit.mkdir()
    u = lp._bench_environment(
        dict(BENCH, cert_dir=str(cert)), "kunde-a", str(arbeit)
    )
    assert not any("postgresql/data" in m for m in u["mounts"]), u["mounts"]


# --------------------------------------------------------------------------- #
# Ein Ablauf, zwei Herkuenfte                                                  #
# --------------------------------------------------------------------------- #


def test_both_paths_run_the_very_same_probe(monkeypatch, compose, tmp_path):
    """Projekt und Pruefstand muessen DASSELBE tun.

    Zwei Umsetzungen derselben Sache laufen frueher oder spaeter auseinander -
    und dann prueft der Pruefstand etwas anderes als das, was getestet wurde.
    """
    gerufen = []
    monkeypatch.setattr(
        lp,
        "_probe",
        lambda umgebung, stanza: gerufen.append((umgebung, stanza))
        or {"result": "passed"},
    )
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    cert = tmp_path / "cert"
    cert.mkdir()
    for f in ("ca.crt", "client.crt", "client.key"):
        (cert / f).write_text("x")

    lp.run_verify(FakeConfig())
    lp.run_verify_bench(dict(BENCH, cert_dir=str(cert)), "kunde-a")

    assert len(gerufen) == 2
    # Beide liefern dieselbe Art Umgebung - nur eben aus anderer Quelle.
    for umgebung, _ in gerufen:
        assert set(umgebung) >= {
            "pgbackrest_image",
            "postgres_image",
            "mounts",
            "run_user",
            "bench",
        }


def test_the_non_root_invocation_differs_per_image():
    """Projektabbild kennt gosu, Pruefstand-Abbild setzt die Kennung."""
    mit_gosu = lp._pgbr_als_benutzer("bild", None)
    assert "gosu" in " ".join(mit_gosu)
    assert "--user" not in mit_gosu

    mit_user = lp._pgbr_als_benutzer("bild", "999:999")
    assert mit_user[:2] == ["--user", "999:999"]
    assert "gosu" not in " ".join(mit_user)


# --------------------------------------------------------------------------- #
# Umschlaege: Passphrase UND Zertifikat kommen vom Anmeldedienst              #
# --------------------------------------------------------------------------- #


UMSCHLAG = {
    "area": "kunde-a",
    "stanza": "kunde-a",
    "repo_host": "db.backup.zebroo.de",
    "repo_port": 443,
    "cipher_type": "aes-256-cbc",
    "cipher_pass": "aus-dem-umschlag",
    "client_cert": "-----BEGIN CERTIFICATE-----\nkunde-a\n-----END CERTIFICATE-----\n",
    "client_key": "-----BEGIN PRIVATE KEY-----\nkunde-a\n-----END PRIVATE KEY-----\n",
}


def _umschlag_ordner(tmp_path, *namen):
    d = tmp_path / "umschlaege"
    d.mkdir(exist_ok=True)
    for n in namen:
        (d / n).write_text("age-chiffrat")
    return str(d)


def test_the_newest_envelope_wins(tmp_path):
    """Eine zweite Freigabe legt eine zweite Datei an, statt zu ueberschreiben.

    Es gilt der juengste Umschlag - er traegt die Zugangsdaten, die zuletzt
    ausgegeben wurden. Der aelteste wuerde ein abgeloestes Zertifikat liefern.
    """
    d = _umschlag_ordner(
        tmp_path,
        "kunde-a-20260101T000000Z.age",
        "kunde-a-20260815T000000Z.age",
        "kunde-b-20260901T000000Z.age",
    )
    assert lp.newest_envelope(d, "kunde-a").endswith(
        "kunde-a-20260815T000000Z.age"
    )


def test_areas_are_derived_from_the_envelopes(tmp_path):
    """Neue Kunden muessen nicht von Hand nachgetragen werden.

    Was nachgetragen werden muss, wird irgendwann vergessen - und ein Bereich,
    den niemand prueft, faellt nicht auf.
    """
    d = _umschlag_ordner(
        tmp_path,
        "kunde-a-20260101T000000Z.age",
        "kunde-b-20260101T000000Z.age",
    )
    assert lp.envelope_areas(d) == ["kunde-a", "kunde-b"]


def test_no_envelope_directory_is_not_an_error(tmp_path):
    assert lp.envelope_areas(None) == []
    assert lp.newest_envelope(str(tmp_path / "weg"), "kunde-a") is None


def test_the_envelope_supplies_passphrase_and_certificate(
    monkeypatch, tmp_path
):
    """Der eigentliche Gewinn: das Zertifikat des KUNDEN kommt mit.

    Damit braucht der Pruefstand kein eigenes, das auf alle Bereiche
    berechtigt waere - pgBackRest kennt kein Nur-Lese-Zertifikat, ein
    Sammelzertifikat duerfte also ueberall auch schreiben.
    """
    d = _umschlag_ordner(tmp_path, "kunde-a-20260101T000000Z.age")
    monkeypatch.setattr(lp, "open_envelope", lambda i, p: UMSCHLAG)
    ergaenzt = lp._from_envelope(
        {"envelope_dir": d, "age_identity": "/etc/age.key"}, "kunde-a"
    )
    assert ergaenzt["cipher_pass"] == "aus-dem-umschlag"
    assert "kunde-a" in ergaenzt["client_cert"]
    assert "kunde-a" in ergaenzt["client_key"]
    assert ergaenzt["repo_host"] == "db.backup.zebroo.de"
    assert ergaenzt["umschlag"] == "kunde-a-20260101T000000Z.age"


def test_explicit_configuration_beats_the_envelope(monkeypatch, tmp_path):
    """Ein Wert von Hand laesst sich uebersteuern, ohne den Umschlag anzufassen."""
    d = _umschlag_ordner(tmp_path, "kunde-a-20260101T000000Z.age")
    monkeypatch.setattr(lp, "open_envelope", lambda i, p: UMSCHLAG)
    ergaenzt = lp._from_envelope(
        {"envelope_dir": d, "age_identity": "/k", "cipher_pass": "von-hand"},
        "kunde-a",
    )
    assert ergaenzt["cipher_pass"] == "von-hand"


def test_a_missing_age_key_is_named_plainly(tmp_path):
    """Ohne privaten Schluessel geht es nicht - und das soll dastehen."""
    d = _umschlag_ordner(tmp_path, "kunde-a-20260101T000000Z.age")
    with pytest.raises(lp.VerifyFailed) as ex:
        lp._from_envelope({"envelope_dir": d}, "kunde-a")
    assert "age_identity" in str(ex.value)

    with pytest.raises(lp.VerifyFailed) as ex:
        lp._from_envelope(
            {"envelope_dir": d, "age_identity": str(tmp_path / "weg.key")},
            "kunde-a",
        )
    assert "nicht da" in str(ex.value)


def test_an_unopenable_envelope_says_so(monkeypatch, tmp_path):
    """Falscher Schluessel ist etwas anderes als ein kaputtes Backup."""
    d = _umschlag_ordner(tmp_path, "kunde-a-20260101T000000Z.age")
    identity = tmp_path / "age.key"
    identity.write_text("x")
    monkeypatch.setattr(
        lp.subprocess,
        "run",
        lambda *a, **kw: mock.Mock(
            returncode=1, stderr="no identity matched", stdout=""
        ),
    )
    with pytest.raises(lp.VerifyFailed) as ex:
        lp.open_envelope(str(identity), str(tmp_path / "u.age"))
    assert "nicht oeffnen" in str(ex.value)
    assert "no identity matched" in str(ex.value)


def test_the_certificate_from_the_envelope_is_written_not_copied(
    monkeypatch, tmp_path
):
    """Aus dem Umschlag kommt Text, kein Pfad - er wird abgelegt, nicht kopiert."""
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    arbeit = tmp_path / "arbeit"
    arbeit.mkdir()
    bench = {
        "repo_host": "db.backup.zebroo.de",
        "pgbackrest_image": "pgbr-pruefstand:2.59.1",
        "client_cert": UMSCHLAG["client_cert"],
        "client_key": UMSCHLAG["client_key"],
        "cipher_pass": "x",
        # ca.crt kommt weiter aus dem Ordner - sie ist fuer alle dieselbe.
        "cert_dir": str(tmp_path / "cert"),
    }
    (tmp_path / "cert").mkdir()
    (tmp_path / "cert" / "ca.crt").write_text("CA")

    lp._bench_environment(bench, "kunde-a", str(arbeit))
    assert "kunde-a" in (arbeit / "cert" / "client.crt").read_text()
    assert "kunde-a" in (arbeit / "cert" / "client.key").read_text()
    assert (arbeit / "cert" / "ca.crt").read_text() == "CA"


def test_the_private_age_key_is_never_mounted(monkeypatch, tmp_path):
    """Der Schluessel oeffnet JEDEN Umschlag - er hat im Container nichts zu suchen.

    Geoeffnet wird auf der Maschine, hinein geht nur das Ergebnis.
    """
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    arbeit = tmp_path / "arbeit2"
    arbeit.mkdir()
    (tmp_path / "cert").mkdir(exist_ok=True)
    (tmp_path / "cert" / "ca.crt").write_text("CA")
    bench = {
        "repo_host": "h",
        "pgbackrest_image": "b",
        "age_identity": "/etc/pgbr-pruefstand/age.key",
        "client_cert": "c",
        "client_key": "k",
        "cipher_pass": "x",
        "cert_dir": str(tmp_path / "cert"),
    }
    u = lp._bench_environment(bench, "kunde-a", str(arbeit))
    assert not any(bench["age_identity"] in m for m in u["mounts"]), u[
        "mounts"
    ]
    # Und auch sonst nichts aus /etc/pgbr-pruefstand - dort liegt der
    # Schluessel, und eingehaengt wird nur der Wegwerf-Ordner.
    assert all(m.startswith(str(arbeit)) for m in u["mounts"]), u["mounts"]


# --------------------------------------------------------------------------- #
# Zweite Bestandsart: Objektspeicher (S3 / MinIO)                              #
# --------------------------------------------------------------------------- #


BENCH_S3 = {
    "repo_type": "s3",
    "s3_endpoint": "192.168.77.44:9000",
    "s3_bucket": "pgbackrest",
    "s3_key": "pgbackrest",
    "s3_key_secret": "geheim",
    "pgbackrest_image": "pgbr-pruefstand:2.59.1",
    "cipher_pass": "passphrase",
    "bench": "pgbr-pruefstand",
}


def test_the_s3_form_addresses_the_bucket_by_path():
    """MinIO adressiert Buckets ueber den Pfad, nicht ueber den Hostnamen.

    Mit der Vorgabe 'host' laeuft jede Anfrage gegen einen Namen, den es im
    DNS nicht gibt - und der Fehler sieht aus wie ein Netzproblem.
    """
    text = lp.bench_conf_text(BENCH_S3, "kunde-a")
    assert "repo1-type=s3" in text
    assert "repo1-s3-uri-style=path" in text
    assert "repo1-s3-bucket=pgbackrest" in text
    assert "repo1-s3-endpoint=192.168.77.44:9000" in text


def test_the_s3_form_has_no_repo_host():
    """Ein Objektspeicher ist kein Repo-Host - beides zugleich waere Unsinn."""
    text = lp.bench_conf_text(BENCH_S3, "kunde-a")
    assert "repo1-host=" not in text
    assert "repo1-host-cert-file" not in text


def test_the_tls_form_has_no_s3_options():
    text = lp.bench_conf_text(BENCH, "kunde-a")
    assert "repo1-type=s3" not in text
    assert "repo1-host=db.backup.zebroo.de" in text


def test_the_storage_certificate_is_verified_not_trusted_blindly():
    """Sonst koennte sich zwischen Pruefstand und Bestand jemand setzen.

    Und die Probe wuerde ihn bestaetigen - eine Rueckspielprobe, die auf einen
    untergeschobenen Bestand hereinfaellt, ist schlimmer als keine.
    """
    text = lp.bench_conf_text(
        dict(BENCH_S3, storage_ca_file="/etc/pgbr-pruefstand/minio-ca.crt"),
        "kunde-a",
    )
    assert "repo1-storage-verify-tls=y" in text
    assert "repo1-storage-ca-file=/etc/pgbackrest/cert/storage-ca.crt" in text


def test_the_encryption_stays_ours_on_s3_too():
    """Der Speicher sieht Chiffrat - egal ob eigener MinIO oder fremder Anbieter."""
    text = lp.bench_conf_text(BENCH_S3, "kunde-a")
    assert "repo1-cipher-pass=passphrase" in text


def test_an_incomplete_s3_config_names_what_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    arbeit = tmp_path / "a"
    arbeit.mkdir()
    with pytest.raises(lp.VerifyFailed) as ex:
        lp._bench_environment(
            {"repo_type": "s3", "s3_endpoint": "x"}, "kunde-a", str(arbeit)
        )
    fehlt = str(ex.value)
    assert "s3_bucket" in fehlt and "s3_key" in fehlt
    # Ein Zertifikatsordner ist bei S3 gerade NICHT noetig - er darf hier auch
    # nicht angemahnt werden, sonst sucht man an der falschen Stelle.
    assert "cert_dir" not in fehlt


def test_s3_needs_no_client_certificate(tmp_path, monkeypatch):
    """Ein Objektspeicher weist uns ueber ein Schluesselpaar aus."""
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    arbeit = tmp_path / "b"
    arbeit.mkdir()
    u = lp._bench_environment(BENCH_S3, "kunde-a", str(arbeit))
    assert u["mounts"] == [f"{arbeit}:/etc/pgbackrest:ro"]
    assert not (arbeit / "cert" / "client.crt").exists()


def test_the_storage_ca_is_copied_into_the_throwaway_folder(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    ca = tmp_path / "minio-ca.crt"
    ca.write_text("CA-INHALT")
    arbeit = tmp_path / "c"
    arbeit.mkdir()
    lp._bench_environment(
        dict(BENCH_S3, storage_ca_file=str(ca)), "kunde-a", str(arbeit)
    )
    assert (arbeit / "cert" / "storage-ca.crt").read_text() == "CA-INHALT"


def test_a_missing_storage_ca_is_named(tmp_path, monkeypatch):
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    arbeit = tmp_path / "d"
    arbeit.mkdir()
    with pytest.raises(lp.VerifyFailed) as ex:
        lp._bench_environment(
            dict(BENCH_S3, storage_ca_file=str(tmp_path / "weg.crt")),
            "kunde-a",
            str(arbeit),
        )
    assert "Speicher-CA" in str(ex.value)


def test_both_repository_kinds_produce_the_same_shape_of_environment(
    tmp_path, monkeypatch
):
    """Danach ist der Ablauf identisch - nur die Herkunft unterscheidet sich."""
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    cert = tmp_path / "cert"
    cert.mkdir()
    for f in ("ca.crt", "client.crt", "client.key"):
        (cert / f).write_text("x")
    a, b = tmp_path / "ea", tmp_path / "eb"
    a.mkdir()
    b.mkdir()

    tls = lp._bench_environment(dict(BENCH, cert_dir=str(cert)), "k", str(a))
    s3 = lp._bench_environment(BENCH_S3, "k", str(b))
    assert set(tls) == set(s3)


def test_the_working_folder_belongs_to_the_container_user_in_both_shapes(
    tmp_path, monkeypatch
):
    """Der Ordner kommt von mkdtemp und gehoert root mit 0700.

    Wird er nicht uebertragen, kann der Container die Konfiguration nicht
    lesen - "Permission denied" auf die eigene pgbackrest.conf. Ein Zweig, der
    frueher zurueckkehrt, darf das nicht verlieren koennen.
    """
    gesehen = []
    monkeypatch.setattr(
        lp.os, "chown", lambda pfad, u, g: gesehen.append(str(pfad))
    )
    cert = tmp_path / "cert"
    cert.mkdir()
    for f in ("ca.crt", "client.crt", "client.key"):
        (cert / f).write_text("x")

    for name, bench in (
        ("tls", dict(BENCH, cert_dir=str(cert))),
        ("s3", BENCH_S3),
    ):
        gesehen.clear()
        arbeit = tmp_path / name
        arbeit.mkdir()
        lp._bench_environment(bench, "k", str(arbeit))
        assert str(arbeit) in gesehen, (name, gesehen)


# --------------------------------------------------------------------------- #
# Welcher Bestand geprueft wurde                                               #
# --------------------------------------------------------------------------- #
#
# Seit es zwei Bestaende gibt (Repo-Host und gespiegelter Objektspeicher),
# entstehen je Bereich ZWEI Nachweise. Sehen die gleich aus, nimmt die
# Ueberwachung den juengsten bestandenen - und ein durchgefallener
# Zweitbestand verschwindet hinter dem bestandenen Erstbestand. Die Probe
# waere dann genau das, was sie aufdecken soll: eine Vermutung.


def test_the_name_of_the_store_comes_from_the_configuration():
    """Ein eigener Name schlaegt die Art - 's3' unterscheidet zwei S3 nicht."""
    assert (
        lp._store_name({"repo_type": "s3", "store": "zweitbestand"})
        == "zweitbestand"
    )
    assert lp._store_name({"repo_type": "s3"}) == "s3"
    assert lp._store_name({"repo_host": "db.backup"}) == "tls"
    # Leerraum ist keine Benennung.
    assert lp._store_name({"store": "  ", "repo_type": "s3"}) == "s3"


def test_every_result_says_which_store_it_came_from(
    monkeypatch, compose, tmp_path
):
    """Auch der Fehlerfall - gerade der.

    Ein Nachweis ohne Bestand ist im Ablageordner nicht zuzuordnen, und
    'gescheitert' ohne die Angabe WO ist keine brauchbare Nachricht.
    """
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    # Ohne Zertifikatsordner scheitert die Vorbereitung - genau der Pfad, der
    # frueher gar kein 'store' getragen hat.
    kaputt = lp.run_verify_bench(
        dict(BENCH_S3, store="zweitbestand", s3_bucket=""), "kunde-a"
    )
    assert kaputt["result"] == "failed"
    assert kaputt["store"] == "zweitbestand"

    gerufen = []
    monkeypatch.setattr(
        lp,
        "_probe",
        lambda umgebung, stanza: gerufen.append(umgebung)
        or {"result": "passed"},
    )
    lp.run_verify(FakeConfig())
    assert gerufen[0]["store"] == "projekt"


def test_the_two_stores_do_not_share_a_file_name(tmp_path, monkeypatch):
    """Zwei Nachweise desselben Bereichs muessen nebeneinander liegen koennen.

    Gleicher Name hiesse: der zweite ueberschreibt den ersten, und die
    Ueberwachung sieht nur noch einen der beiden Bestaende.
    """
    from click.testing import CliRunner

    ergebnisse = [
        {
            "area": "kunde-a",
            "store": "erstbestand",
            "result": "passed",
            "backup": "b",
            "rows": 1,
            "table": "t",
            "seconds": 1,
        },
        {
            "area": "kunde-a",
            "store": "zweitbestand",
            "result": "passed",
            "backup": "b",
            "rows": 1,
            "table": "t",
            "seconds": 1,
        },
    ]
    monkeypatch.setattr(
        lp, "run_verify_bench", lambda bench, stanza: ergebnisse.pop(0)
    )
    conf = tmp_path / "bench.json"
    conf.write_text(json.dumps({"stanzas": {"kunde-a": {}}}))
    ziel = tmp_path / "ergebnisse"

    # Zweimal aufrufen, wie es der Laeufer je Konfiguration tut.
    runner = CliRunner()
    for _ in range(2):
        runner.invoke(
            lp.pgbackrest_verify,
            ["--bench-config", str(conf), "--report-to", str(ziel)],
            obj=FakeConfig(),
            standalone_mode=False,
        )

    namen = sorted(p.name for p in ziel.glob("*.json"))
    assert len(namen) == 2, namen
    assert any("-erstbestand-" in n for n in namen), namen
    assert any("-zweitbestand-" in n for n in namen), namen


# --------------------------------------------------------------------------- #
# Bestandspruefung (`pgbackrest verify`)                                       #
# --------------------------------------------------------------------------- #
#
# Die gefaehrlichste Eigenschaft dieses Befehls: er meldet `status: error` und
# beendet sich trotzdem mit 0. Wer den Rueckgabewert prueft, bekommt fuer ein
# kaputtes Repository ein gruenes Ergebnis.


AUSGABE_SAUBER = """\
2026-08-31 19:39:03.383 P00   INFO: verify command begin 2.59.1
2026-08-31 19:39:03.383 P00 DETAIL: archiveId: 17-1, wal start: 000000020000000000000014, wal stop: 000000020000000000000032
2026-08-31 19:39:03.383 P00 DETAIL: statistics: {"http.client":{"total":1}}
2026-08-31 19:39:03.383 P00   INFO: verify command end: completed successfully (999ms)
"""

# Echte Ausgabe vom 31.08.2026 (gekuerzt): DREI Abschnitte statt einem, weil
# WAL fehlt. pgBackRest nennt das NICHT Fehler und endet mit 0.
OUTPUT_WITH_GAPS = """\
2026-08-31 19:39:03.383 P00   INFO: verify command begin 2.59.1
2026-08-31 19:39:03.383 P00 DETAIL: archiveId: 17-1, wal start: 000000020000000000000014, wal stop: 000000020000000000000021
2026-08-31 19:39:03.383 P00 DETAIL: archiveId: 17-1, wal start: 000000020000000000000023, wal stop: 000000020000000000000024
2026-08-31 19:39:03.383 P00 DETAIL: archiveId: 17-1, wal start: 00000002000000000000002B, wal stop: 00000002000000000000002F
2026-08-31 19:39:03.383 P00   INFO: verify command end: completed successfully (999ms)
"""

AUSGABE_KAPUTT = """\
2026-08-31 18:53:15.864 P00   INFO: verify command begin 2.59.1
2026-08-31 18:53:15.889 P00   INFO: stanza: kunde-a
                                    status: error
                                      No usable backup.info file
2026-08-31 18:53:15.889 P00   INFO: verify command end: completed successfully
"""

AUSGABE_ABGEBROCHEN = """\
2026-08-31 18:53:15.864 P00   INFO: verify command begin 2.59.1
"""


def test_a_clean_run_has_no_verdict_line():
    """Der Fund, der die erste Fassung widerlegt hat.

    verify gibt bei heilem Bestand GAR KEINE Statuszeile aus. Wer auf
    "status: ok" wartet, haelt jeden gesunden Bestand fuer kaputt - und
    schaltet den Waechter nach der dritten Fehlmeldung ab.
    """
    urteil, meldungen, bereiche = lp._read_verify_output(
        AUSGABE_SAUBER, "kunde-a"
    )
    assert urteil == "ok"
    assert meldungen == []
    assert len(bereiche) == 1


def _count(bereiche, starts):
    return lp._count_wal_gaps(bereiche, starts, lp.WAL_SEGMENT_SIZE)


def test_gaps_are_counted_but_are_not_a_failure():
    """Luecken sind die eigentliche Frage - aber kein Fehlschlag.

    Vor der ersten Sicherung ist eine Luecke normal; ein harter Fehlschlag
    darauf waere ein Waechter, der bei jeder neuen Instanz schreit. Gezaehlt
    und gemeldet wird sie trotzdem: zwischen zwei Abschnitten fuehrt kein Weg
    auf einen Zeitpunkt zurueck.
    """
    urteil, meldungen, bereiche = lp._read_verify_output(
        OUTPUT_WITH_GAPS, "kunde-a"
    )
    assert urteil == "ok"
    assert len(bereiche) == 3
    assert _count(bereiche, {})[0] == 2
    assert _count([], {}) == (0, 0)


def test_a_damaged_repository_is_a_failure_even_though_pgbackrest_exits_zero_2():
    urteil, meldungen, _ = lp._read_verify_output(AUSGABE_KAPUTT, "kunde-a")
    assert urteil == "error"
    assert any("No usable backup.info" in m for m in meldungen), meldungen


def test_a_run_that_never_finished_is_not_ok():
    """Kein 'command end' heisst: wir wissen nichts. Nicht 'heil'."""
    urteil, _, _ = lp._read_verify_output(AUSGABE_ABGEBROCHEN, "kunde-a")
    assert urteil is None


def _fake_bench_environment(monkeypatch, ausgabe):
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    monkeypatch.setattr(
        lp,
        "_bench_environment",
        lambda bench, stanza, ordner: {
            "pgbackrest_image": "bild",
            "postgres_image": "bild",
            "mounts": [],
            "run_user": None,
        },
    )
    monkeypatch.setattr(
        lp,
        "_docker",
        lambda *a, **kw: mock.Mock(stdout=ausgabe, stderr="", returncode=0),
    )


def test_the_result_carries_the_gaps(monkeypatch):
    """Das Ergebnis muss die Luecken tragen, sonst sieht sie niemand."""
    _fake_bench_environment(monkeypatch, OUTPUT_WITH_GAPS)
    e = lp.run_repo_verify_bench(
        dict(BENCH_S3, store="zweitbestand"), "kunde-a"
    )
    assert e["result"] == "passed"
    assert e["wal_gaps"] == 2
    assert len(e["wal_bereiche"]) == 3
    assert e["store"] == "zweitbestand"
    assert e["kind"] == "repo-verify"


# Aelteste Sicherung beginnt bei ...25: die Luecke 21..23 liegt davor, nur
# die Luecke 24..2B trifft eine Wiederherstellung.
INFO_MIT_SICHERUNGEN = json.dumps(
    [
        {
            "db": [
                {"id": 1, "version": "16"},
                {"id": 2, "version": "17"},
            ],
            "backup": [
                {
                    "database": {"id": 1},
                    "archive": {"start": "000000010000000000000003"},
                },
                {
                    "database": {"id": 2},
                    "archive": {"start": "00000002000000000000002C"},
                },
                {
                    "database": {"id": 2},
                    "archive": {"start": "000000020000000000000025"},
                },
            ],
        }
    ]
)


def _fake_docker_mit_info(monkeypatch, ausgabe, info):
    _fake_bench_environment(monkeypatch, ausgabe)

    def docker(*args, **kw):
        if "info" in args:
            if isinstance(info, Exception):
                raise info
            return mock.Mock(stdout=info, stderr="", returncode=0)
        return mock.Mock(stdout=ausgabe, stderr="", returncode=0)

    monkeypatch.setattr(lp, "_docker", docker)


def test_oldest_backup_start_per_archive_id():
    starts = lp._oldest_backup_starts(json.loads(INFO_MIT_SICHERUNGEN))
    assert starts == {
        ("16-1", "00000001"): "000000010000000000000003",
        ("17-2", "00000002"): "000000020000000000000025",
    }
    assert lp._oldest_backup_starts([]) == {}


def test_only_gaps_after_the_oldest_backup_count():
    """Eine Luecke vor der aeltesten Sicherung ist normal, danach nicht."""
    _, _, bereiche = lp._read_verify_output(OUTPUT_WITH_GAPS, "kunde-a")

    def zaehle(bereiche, starts):
        return _count(bereiche, starts)[1]

    assert (
        zaehle(bereiche, {("17-1", "00000002"): "000000020000000000000014"})
        == 2
    )
    assert (
        zaehle(bereiche, {("17-1", "00000002"): "000000020000000000000025"})
        == 1
    )
    assert (
        zaehle(bereiche, {("17-1", "00000002"): "000000020000000000000030"})
        == 0
    )
    # archiveId ohne Sicherung (Rest vor einem Upgrade): zaehlt nicht.
    assert (
        zaehle(bereiche, {("18-2", "00000002"): "000000020000000000000014"})
        == 0
    )


def test_the_result_carries_the_gaps_after_the_oldest_backup(monkeypatch):
    info = json.dumps(
        [
            {
                "db": [{"id": 1, "version": "17"}],
                "backup": [
                    {
                        "database": {"id": 1},
                        "archive": {"start": "000000020000000000000025"},
                    }
                ],
            }
        ]
    )
    _fake_docker_mit_info(monkeypatch, OUTPUT_WITH_GAPS, info)
    e = lp.run_repo_verify_bench(dict(BENCH_S3), "kunde-a")
    assert e["result"] == "passed"
    assert e["wal_gaps"] == 2
    assert e["wal_gaps_after_backup"] == 1
    assert "wal_gaps_note" not in e


def test_unreadable_backups_count_every_gap(monkeypatch):
    """Nicht gemessen darf nicht wie 'keine Luecke' aussehen."""
    _fake_docker_mit_info(
        monkeypatch, OUTPUT_WITH_GAPS, RuntimeError("kein Repo")
    )
    e = lp.run_repo_verify_bench(dict(BENCH_S3), "kunde-a")
    assert e["result"] == "passed"
    assert e["wal_gaps_after_backup"] == 2
    assert "kein Repo" in e["wal_gaps_note"]


def test_no_gaps_needs_no_info_call(monkeypatch):
    _fake_docker_mit_info(
        monkeypatch, AUSGABE_SAUBER, RuntimeError("darf nicht laufen")
    )
    e = lp.run_repo_verify_bench(dict(BENCH_S3), "kunde-a")
    assert e["wal_gaps_after_backup"] == 0
    assert "wal_gaps_note" not in e


# The archive of a real false alarm: timeline 1 is complete and carries every
# backup, timeline 2 is a side branch (e.g. a restored copy that archived a
# few segments into the same repository) running parallel to it.
SIDE_BRANCH = """\
2026-12-20 05:31:03.383 P00   INFO: verify command begin 2.59.1
2026-12-20 05:31:03.383 P00 DETAIL: archiveId: 17-1, wal start: 00000001000000D900000010, wal stop: 00000001000000DA00000020
2026-12-20 05:31:03.383 P00 DETAIL: archiveId: 17-1, wal start: 00000002000000D900000089, wal stop: 00000002000000D900000092
2026-12-20 05:31:03.383 P00   INFO: verify command end: completed successfully (999ms)
"""

# The same, but one segment (...DA00000005) is missing on timeline 1.
SIDE_BRANCH_AND_GAP = """\
2026-12-20 05:31:03.383 P00   INFO: verify command begin 2.59.1
2026-12-20 05:31:03.383 P00 DETAIL: archiveId: 17-1, wal start: 00000001000000D900000010, wal stop: 00000001000000DA00000004
2026-12-20 05:31:03.383 P00 DETAIL: archiveId: 17-1, wal start: 00000001000000DA00000006, wal stop: 00000001000000DA00000020
2026-12-20 05:31:03.383 P00 DETAIL: archiveId: 17-1, wal start: 00000002000000D900000089, wal stop: 00000002000000D900000092
2026-12-20 05:31:03.383 P00   INFO: verify command end: completed successfully (999ms)
"""

THE_SWITCH = [
    {
        "archive": "17-1",
        "timeline": "00000002",
        "von": "00000002000000D900000089",
        "bis": "00000002000000D900000092",
    }
]


def _info_with_starts(*starts):
    return json.dumps(
        [
            {
                "db": [{"id": 1, "version": "17"}],
                "backup": [
                    {"database": {"id": 1}, "archive": {"start": s}}
                    for s in starts
                ],
            }
        ]
    )


def test_a_side_branch_is_a_timeline_switch_and_not_a_gap(monkeypatch):
    _fake_docker_mit_info(
        monkeypatch,
        SIDE_BRANCH,
        _info_with_starts(
            "00000001000000D900000010", "00000001000000DA00000015"
        ),
    )
    e = lp.run_repo_verify_bench(dict(BENCH_S3), "kunde-a")
    assert e["result"] == "passed"
    assert e["wal_gaps"] == 0
    assert e["wal_gaps_after_backup"] == 0
    assert e["wal_timeline_switches"] == THE_SWITCH
    assert "wal_gaps_note" not in e


def test_a_real_gap_beside_a_side_branch_still_counts(monkeypatch):
    _fake_docker_mit_info(
        monkeypatch,
        SIDE_BRANCH_AND_GAP,
        _info_with_starts("00000001000000D900000010"),
    )
    e = lp.run_repo_verify_bench(dict(BENCH_S3), "kunde-a")
    assert e["wal_gaps"] == 1
    assert e["wal_gaps_after_backup"] == 1
    assert e["wal_timeline_switches"] == THE_SWITCH


def test_a_timeline_with_its_own_backup_is_expected(monkeypatch):
    """After a promotion and a fresh backup there is nothing to report."""
    _fake_docker_mit_info(
        monkeypatch,
        SIDE_BRANCH,
        _info_with_starts(
            "00000001000000D900000010", "00000002000000D900000090"
        ),
    )
    e = lp.run_repo_verify_bench(dict(BENCH_S3), "kunde-a")
    assert e["wal_gaps_after_backup"] == 0
    assert e["wal_timeline_switches"] == []


def _ranges(*abschnitte, archive="17-1"):
    """ "1:03-05" -> timeline 1, segments 03 to 05."""
    bereiche = []
    for abschnitt in abschnitte:
        zeitlinie, spanne = abschnitt.split(":")
        von, bis = spanne.split("-")
        bereiche.append(
            {
                "archive": archive,
                "von": _segment(zeitlinie, von),
                "bis": _segment(zeitlinie, bis),
            }
        )
    return bereiche


def _segment(zeitlinie, position):
    return f"{int(zeitlinie):08X}{int(position, 16):016X}"


def _starts(*sicherungen, archive="17-1"):
    return {
        (archive, f"{int(zeitlinie):08X}"): _segment(zeitlinie, position)
        for zeitlinie, position in (s.split(":") for s in sicherungen)
    }


@pytest.mark.parametrize(
    "abschnitte, sicherungen, erwartet",
    [
        # Clean promotion: the new timeline begins in the segment the old one
        # ended in, or in the next one.
        (["1:03-05", "2:05-20"], ["1:03", "2:10"], (0, 0)),
        (["1:03-05", "2:06-20"], ["1:03", "2:10"], (0, 0)),
        (["1:03-05", "2:06-20"], ["1:03"], (0, 0)),
        (["1:03-05", "2:06-20"], ["2:10"], (0, 0)),
        # ... also across the end of a WAL log file.
        (["1:03-FF", "2:100000000-100000005"], ["1:03"], (0, 0)),
        (["1:03-FF", "2:100000001-100000005"], ["1:03"], (1, 1)),
        # WAL missing exactly at the switch.
        (["1:03-05", "2:09-30"], ["1:03", "2:20"], (1, 1)),
        (["1:03-05", "2:09-30"], ["1:03"], (1, 1)),
        # ... but no backup from before it: nobody restores across it.
        (["1:03-05", "2:09-30"], ["2:20"], (1, 0)),
        (["1:03-05", "2:09-30"], ["2:09"], (1, 0)),
        # Hole on the new timeline before its own first backup: the way from
        # the backup on timeline 1 leads through it.
        (["1:03-05", "2:06-08", "2:11-30"], ["1:03", "2:20"], (1, 1)),
        (["1:03-05", "2:06-08", "2:11-30"], ["1:03"], (1, 1)),
        (["1:03-05", "2:06-08", "2:11-30"], ["2:20"], (1, 0)),
        # Not if the older backup began after the new timeline branched off.
        (["1:03-30", "2:06-08", "2:11-30"], ["1:10", "2:20"], (1, 0)),
        # The WAL begins after the start of the backup it belongs to. Counted
        # once, even if it is a hole at the switch as well.
        (["1:03-05", "2:23-30"], ["2:20"], (1, 1)),
        (["1:03-05", "2:23-30"], ["1:03", "2:20"], (1, 1)),
        (["1:03-30", "2:23-30"], ["1:03", "2:20"], (1, 1)),
        # A gap right before the oldest backup is none a restore hits.
        (["1:03-05", "1:09-30"], ["1:09"], (1, 0)),
        (["1:03-05", "1:09-30"], ["1:08"], (1, 1)),
        # A timeline parallel to timeline 1 is no gap, but a hole in it is:
        # after a point-in-time restore it is the line in use.
        (["1:03-30", "2:10-12"], ["1:03"], (0, 0)),
        (["1:03-30", "2:10-12", "2:15-20"], ["1:03"], (1, 1)),
        # ... unless every backup began after it branched off.
        (["1:03-30", "2:10-12", "2:15-20"], ["1:11"], (1, 0)),
        # Its end does not hide the WAL missing at a later promotion of
        # timeline 1.
        (["1:03-30", "2:10-50", "3:35-40"], ["1:03"], (1, 1)),
        (["1:03-30", "2:10-50", "3:55-60"], ["1:03"], (1, 1)),
        (["1:03-30", "2:10-50", "3:31-40"], ["1:03"], (0, 0)),
        # ... but a timeline beginning right at its end continues it, and
        # the next one continues that.
        (["1:03-30", "2:10-50", "3:50-60"], ["1:03"], (0, 0)),
        (["1:03-30", "2:10-50", "3:51-60", "4:61-70"], ["1:03"], (0, 0)),
        (["1:03-30", "2:10-50", "3:51-60", "4:63-70"], ["1:03"], (1, 1)),
        # With a backup of its own it is a line in use like timeline 1.
        (["1:03-30", "2:10-50", "3:35-40"], ["1:03", "2:12"], (0, 0)),
        # Three timelines: the highest older position decides.
        (["1:03-05", "2:06-10", "3:11-20"], ["1:03"], (0, 0)),
        (["1:03-05", "2:06-10", "3:13-20"], ["1:03"], (1, 1)),
        # Backups unreadable: every gap counts.
        (["1:03-05", "2:09-10", "2:13-20"], None, (2, 2)),
    ],
)
def test_gaps_around_a_timeline_switch(abschnitte, sicherungen, erwartet):
    starts = None if sicherungen is None else _starts(*sicherungen)
    assert _count(_ranges(*abschnitte), starts) == erwartet


def test_archive_ids_are_never_compared_with_each_other():
    """After a major upgrade the timeline starts again at 1."""
    bereiche = _ranges("1:03-05", archive="16-1") + _ranges(
        "1:09-20", "2:30-35", archive="17-2"
    )
    # Only the hole between timeline 1 and 2 of 17-2.
    assert _count(bereiche, _starts("1:03", archive="16-1")) == (1, 0)
    assert _count(bereiche, _starts("1:09", archive="17-2")) == (1, 1)
    assert _count(bereiche[:2], _starts("1:03", archive="16-1")) == (0, 0)


def test_the_switch_uses_the_segment_size_of_the_area(monkeypatch):
    """With 64 MiB segments ...3F is the last one of a WAL log file."""
    ausgabe = """\
2026-12-20 05:31:03.383 P00   INFO: verify command begin 2.59.1
2026-12-20 05:31:03.383 P00 DETAIL: archiveId: 17-1, wal start: 000000010000000100000010, wal stop: 00000001000000010000003F
2026-12-20 05:31:03.383 P00 DETAIL: archiveId: 17-1, wal start: 000000020000000200000000, wal stop: 000000020000000200000005
2026-12-20 05:31:03.383 P00   INFO: verify command end: completed successfully (999ms)
"""
    info = _info_with_starts("000000010000000100000010")
    _fake_docker_mit_info(monkeypatch, ausgabe, info)
    e = lp.run_repo_verify_bench(dict(BENCH_S3), "kunde-a")
    assert (e["wal_gaps"], e["wal_gaps_after_backup"]) == (1, 1)
    e = lp.run_repo_verify_bench(
        dict(BENCH_S3, wal_segment_size=64 * 1024 * 1024), "kunde-a"
    )
    assert (e["wal_gaps"], e["wal_gaps_after_backup"]) == (0, 0)


def test_an_older_timeline_without_a_backup_is_the_past():
    """Leftovers from before the oldest backup are no unexpected switch."""
    bereiche = [
        {"archive": "17-1", "von": von, "bis": von}
        for von in ("000000010000000000000003", "000000020000000000000004")
    ]
    starts = {("17-1", "00000002"): "000000020000000000000004"}
    assert lp._wal_timeline_switches(bereiche, starts) == []
    # An archiveId without any backup (before a major upgrade) neither.
    assert lp._wal_timeline_switches(bereiche, {}) == []


def test_unreadable_backups_report_every_timeline_switch(monkeypatch):
    """Not judged must not look like 'no switch'."""
    _fake_docker_mit_info(
        monkeypatch, SIDE_BRANCH_AND_GAP, RuntimeError("kein Repo")
    )
    e = lp.run_repo_verify_bench(dict(BENCH_S3), "kunde-a")
    assert e["wal_gaps_after_backup"] == 1
    assert e["wal_timeline_switches"] == THE_SWITCH
    assert "kein Repo" in e["wal_gaps_note"]


def test_the_console_names_a_side_branch_without_calling_it_a_gap(
    monkeypatch, tmp_path
):
    from click.testing import CliRunner

    _fake_docker_mit_info(
        monkeypatch,
        SIDE_BRANCH,
        _info_with_starts("00000001000000D900000010"),
    )
    config = tmp_path / "bench.json"
    config.write_text(json.dumps(BENCH_S3))
    result = CliRunner().invoke(
        lp.pgbackrest_repo_verify,
        ["--bench-config", str(config), "--stanza", "kunde-a"],
        obj=FakeConfig(),
    )
    assert result.exit_code == 0, result.output
    assert "Luecke" not in result.output
    assert "Zeitlinie" in result.output
    assert "00000002000000D900000089..00000002000000D900000092" in (
        result.output
    )


def test_a_damaged_repository_still_fails(monkeypatch):
    _fake_bench_environment(monkeypatch, AUSGABE_KAPUTT)
    e = lp.run_repo_verify_bench(dict(BENCH_S3), "kunde-a")
    assert e["result"] == "failed"
    assert "No usable backup.info" in e["error"]


def test_an_aborted_run_fails_rather_than_passing(monkeypatch):
    _fake_bench_environment(monkeypatch, AUSGABE_ABGEBROCHEN)
    e = lp.run_repo_verify_bench(dict(BENCH_S3), "kunde-a")
    assert e["result"] == "failed"
    assert "nicht durchgelaufen" in e["error"]


def test_verify_runs_with_detail_logging(monkeypatch):
    """Ohne detail stehen die WAL-Bereiche gar nicht im Log."""
    gerufen = []
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    monkeypatch.setattr(
        lp,
        "_bench_environment",
        lambda bench, stanza, ordner: {
            "pgbackrest_image": "bild",
            "postgres_image": "bild",
            "mounts": [],
            "run_user": None,
        },
    )

    def fake_docker(*a, **kw):
        gerufen.append(a)
        return mock.Mock(stdout=AUSGABE_SAUBER, stderr="", returncode=0)

    monkeypatch.setattr(lp, "_docker", fake_docker)
    lp.run_repo_verify_bench(dict(BENCH_S3), "kunde-a")
    assert any("--log-level-console=detail" in a for a in gerufen[0]), gerufen


# --------------------------------------------------------------------------- #
# Aktualitaet: zurueckspielbar allein reicht nicht                             #
# --------------------------------------------------------------------------- #

JETZT = 1_791_400_000
STUNDE = 3600


def test_the_stop_time_of_the_tested_backup_is_reported(monkeypatch):
    """Ohne die Stoppzeit laesst sich nicht sagen, WIE ALT der Stand ist."""
    _info(
        monkeypatch,
        [
            {
                "status": {"code": 0},
                "backup": [
                    {"label": "alt", "timestamp": {"stop": 100}},
                    {"label": "neu", "timestamp": {"stop": 200}},
                ],
            }
        ],
    )
    label, _, stop = lp._verify_latest_backup(FakeConfig(), "kunde", "img", [])
    assert (label, stop) == ("neu", 200)


def _probe_ohne_docker(monkeypatch, stop):
    """_probe mit allem Aeusseren ersetzt - nur die Entscheidung bleibt echt."""
    zurueckgespielt = []
    monkeypatch.setattr(lp.time, "time", lambda: JETZT)
    monkeypatch.setattr(
        lp,
        "_verify_latest_backup",
        lambda *a, **kw: ("20261007-020002D", "17", stop),
    )
    monkeypatch.setattr(lp, "_verify_pg_image", lambda *a: "pg")
    monkeypatch.setattr(
        lp, "_docker", lambda *a, **kw: zurueckgespielt.append(a)
    )
    monkeypatch.setattr(
        lp,
        "_verify_start_and_read",
        lambda *a, **kw: {"database": "db", "table": "t", "rows": 1},
    )
    monkeypatch.setattr(lp, "_verify_cleanup", lambda *a: None)
    return zurueckgespielt


UMGEBUNG = {
    "pgbackrest_image": "pgbr",
    "postgres_image": "pg",
    "mounts": [],
    "store": "erstbestand",
}


def test_a_stale_backup_fails_the_probe(monkeypatch):
    """Am 08.10.2026 bestand ein Bereich mit einem Stand vom Vortag.

    Die Probe sagte "passed", weil sich die Sicherung zurueckspielen liess -
    dass sie einen Tag zu alt war, fragte niemand. Genau das ist der Fehler,
    der erst im Ernstfall auffaellt.
    """
    zurueckgespielt = _probe_ohne_docker(monkeypatch, JETZT - 50 * STUNDE)
    erg = lp._probe(dict(UMGEBUNG), "kunde")
    assert erg["result"] == "failed"
    assert "zu alt" in erg["error"]
    assert erg["backup_age"] == 50 * STUNDE
    # Eine zu alte Sicherung braucht man nicht erst zurueckzuspielen. (Nur
    # nachgesehen wird, ob alte Volumes herumliegen - das legt nichts an.)
    assert [a for a in zurueckgespielt if a[:2] != ("volume", "ls")] == []


def test_a_fresh_backup_passes_and_its_age_is_recorded(monkeypatch):
    _probe_ohne_docker(monkeypatch, JETZT - 3 * STUNDE)
    erg = lp._probe(dict(UMGEBUNG), "kunde")
    assert erg["result"] == "passed", erg.get("error")
    assert erg["backup_stop"] == JETZT - 3 * STUNDE
    assert erg["backup_age"] == 3 * STUNDE


def test_a_backup_without_stop_time_does_not_pass(monkeypatch):
    """Unbekanntes Alter ist kein junges Alter."""
    _probe_ohne_docker(monkeypatch, None)
    erg = lp._probe(dict(UMGEBUNG), "kunde")
    assert erg["result"] == "failed"
    assert "Alter" in erg["error"]


def test_the_age_limit_can_be_set_per_area(monkeypatch, tmp_path):
    """Ein Bereich, der nur woechentlich sichert, braucht eine eigene Schwelle."""
    gerufen = []
    monkeypatch.setattr(
        lp,
        "_probe",
        lambda umgebung, stanza: gerufen.append(umgebung) or {},
    )
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    cert = tmp_path / "cert"
    cert.mkdir()
    for f in ("ca.crt", "client.crt", "client.key"):
        (cert / f).write_text("x")
    bench = dict(
        BENCH,
        cert_dir=str(cert),
        stanzas={"woechentlich": {"max_backup_age": 8 * 86400}},
    )

    lp.run_verify_bench(bench, "kunde-a")
    lp.run_verify_bench(bench, "woechentlich")

    assert gerufen[0]["max_backup_age"] == lp.VERIFY_MAX_BACKUP_AGE
    assert gerufen[1]["max_backup_age"] == 8 * 86400


# --------------------------------------------------------------------------- #
# Aufraeumen nach einem Zeitablauf                                             #
# --------------------------------------------------------------------------- #


class FakeDocker:
    """Ein docker, der mitschreibt und bei Bedarf haengenbleibt.

    `haengt` ist ein Merkmal der Kommandozeile (z.B. "restore"): passt es,
    gibt es wie im echten Fall ein TimeoutExpired - der Container dahinter
    laeuft weiter und haelt das Volume.
    """

    def __init__(self, haengt=None, volume_rm_rc=0, antworten=None):
        self.aufrufe = []
        self.haengt = haengt
        self.volume_rm_rc = volume_rm_rc
        # Anfang der Kommandozeile -> (rc, stdout, stderr) oder eine Ausnahme
        self.antworten = antworten or {}

    def __call__(self, *args, timeout=1800, check=True):
        self.aufrufe.append(args)
        if self.haengt and self.haengt in args:
            raise lp.subprocess.TimeoutExpired(["docker", *args], timeout)
        for anfang, antwort in self.antworten.items():
            if args[: len(anfang)] == anfang:
                if isinstance(antwort, Exception):
                    raise antwort
                rc, stdout, stderr = antwort
                return mock.Mock(returncode=rc, stdout=stdout, stderr=stderr)
        if args[:2] == ("volume", "rm") and self.volume_rm_rc:
            return mock.Mock(
                returncode=self.volume_rm_rc,
                stdout="",
                stderr="Error response from daemon: volume is in use",
            )
        return mock.Mock(returncode=0, stdout="", stderr="")

    def restore_name(self):
        for args in self.aufrufe:
            if "restore" in args and "--name" in args:
                return args[args.index("--name") + 1]
        return None


def _probe_bis_zum_restore(monkeypatch, docker):
    monkeypatch.setattr(lp.time, "time", lambda: JETZT)
    monkeypatch.setattr(
        lp,
        "_verify_latest_backup",
        lambda *a, **kw: ("20261012-020001D", "17", JETZT - 3 * STUNDE),
    )
    monkeypatch.setattr(lp, "_verify_pg_image", lambda *a: "pg")
    monkeypatch.setattr(lp, "_docker", docker)
    monkeypatch.setattr(
        lp,
        "_verify_start_and_read",
        lambda *a, **kw: {"database": "db", "table": "t", "rows": 1},
    )


def test_a_restore_that_times_out_leaves_no_container_behind(monkeypatch):
    """12.10.2026: der Restore von powerhouse_cicd lief ueber 3600 s.

    Der Zeitablauf beendet nur den docker-CLIENT. Der Restore-Container lief
    namenlos weiter und hielt das Volume, `volume rm` scheiterte still - sieben
    solcher Volumes (178 GB) haben den Pruefstand vollgemacht. Deshalb hat der
    Restore-Container einen Namen und wird vor dem Volume entfernt.
    """
    docker = FakeDocker(haengt="restore")
    _probe_bis_zum_restore(monkeypatch, docker)

    erg = lp._probe(dict(UMGEBUNG), "kunde")

    assert erg["result"] == "failed"
    assert "TimeoutExpired" in erg["error"]
    name = docker.restore_name()
    assert name, "der Restore-Container braucht einen Namen"
    entfernt = [a for a in docker.aufrufe if a[:2] == ("rm", "-f")]
    assert any(name in a for a in entfernt), entfernt
    reihenfolge = [a[:2] for a in docker.aufrufe]
    assert reihenfolge.index(("volume", "rm")) > max(
        i for i, a in enumerate(docker.aufrufe) if name in a and a[0] == "rm"
    )


def test_containers_still_holding_the_volume_are_removed(monkeypatch):
    """Auch ein namenloser Hilfscontainer (chown, pg_controldata) darf das
    Volume nicht festhalten - aufgeraeumt wird alles, was es eingehaengt hat.
    """
    docker = FakeDocker(haengt="restore")
    _probe_bis_zum_restore(monkeypatch, docker)

    lp._probe(dict(UMGEBUNG), "kunde")

    abfragen = [a for a in docker.aufrufe if a[:2] == ("ps", "-aq")]
    assert abfragen, docker.aufrufe
    assert any(
        any(x.startswith("volume=verify_kunde_") for x in a) for a in abfragen
    )


def test_a_failed_volume_removal_is_reported_not_swallowed(monkeypatch):
    """Ein liegengebliebenes Volume muss im Nachweis stehen.

    Das Ergebnis der Probe kippt es nicht - die Sicherung ist deswegen nicht
    schlechter. Aber ohne den Vermerk merkt es erst die volle Platte.
    """
    docker = FakeDocker(volume_rm_rc=1)
    _probe_bis_zum_restore(monkeypatch, docker)

    erg = lp._probe(dict(UMGEBUNG), "kunde")

    assert erg["result"] == "passed", erg.get("error")
    assert "volume is in use" in erg["cleanup_error"]
    assert "verify_kunde_" in erg["cleanup_error"]


def test_the_user_data_queries_use_the_given_role(monkeypatch):
    """A cluster created with POSTGRES_USER=<name> has no role "postgres"."""
    rollen = []
    antworten = ["meinedb", "public.t", "3"]

    def query(*a, **kw):
        rollen.append(kw.get("user"))
        return mock.Mock(stdout=antworten.pop(0), returncode=0)

    monkeypatch.setattr(lp, "_verify_query", query)
    lp._verify_read_user_data("c", user="forgejo")
    assert rollen == ["forgejo"] * 3


def test_psql_connects_as_postgres_unless_told_otherwise(monkeypatch):
    aufrufe = []
    monkeypatch.setattr(
        lp, "_docker", lambda *a, **kw: aufrufe.append(a) or mock.Mock()
    )
    lp._verify_query("c", "SELECT 1")
    lp._verify_query("c", "SELECT 1", user="forgejo")
    assert aufrufe[0][aufrufe[0].index("-U") + 1] == "postgres"
    assert aufrufe[1][aufrufe[1].index("-U") + 1] == "forgejo"


def test_the_probe_hands_the_role_to_the_start(monkeypatch):
    rollen = []
    _probe_bis_zum_restore(
        monkeypatch, lambda *a, **kw: mock.Mock(returncode=0, stdout="")
    )
    monkeypatch.setattr(
        lp,
        "_verify_start_and_read",
        lambda *a, **kw: rollen.append(kw.get("user"))
        or {"database": "db", "table": "t", "rows": 1},
    )
    monkeypatch.setattr(lp, "_verify_cleanup", lambda *a: None)
    lp._probe(dict(UMGEBUNG), "kunde")
    lp._probe(dict(UMGEBUNG, db_user="forgejo"), "kunde")
    assert rollen == [lp.VERIFY_DB_USER, "forgejo"]


def test_a_clean_cleanup_leaves_no_note(monkeypatch):
    _probe_bis_zum_restore(monkeypatch, FakeDocker())
    erg = lp._probe(dict(UMGEBUNG), "kunde")
    assert erg["result"] == "passed", erg.get("error")
    assert "cleanup_error" not in erg


def test_the_restore_timeout_is_handed_to_docker(monkeypatch):
    zeiten = {}

    def docker(*args, timeout=1800, check=True):
        if "restore" in args:
            zeiten["restore"] = timeout
        return mock.Mock(returncode=0, stdout="", stderr="")

    _probe_bis_zum_restore(monkeypatch, docker)
    lp._probe(dict(UMGEBUNG), "kunde")
    assert zeiten["restore"] == lp.VERIFY_RESTORE_TIMEOUT

    lp._probe(dict(UMGEBUNG, restore_timeout=3 * STUNDE), "kunde")
    assert zeiten["restore"] == 3 * STUNDE


def test_the_restore_timeout_can_be_set_per_area(monkeypatch, tmp_path):
    """Ein grosser Bereich braucht laenger zum Zurueckspielen als ein kleiner."""
    gerufen = []
    monkeypatch.setattr(
        lp,
        "_probe",
        lambda umgebung, stanza: gerufen.append(umgebung) or {},
    )
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    cert = tmp_path / "cert"
    cert.mkdir()
    for f in ("ca.crt", "client.crt", "client.key"):
        (cert / f).write_text("x")
    bench = dict(
        BENCH,
        cert_dir=str(cert),
        stanzas={"gross": {"restore_timeout": 3 * STUNDE}},
    )

    lp.run_verify_bench(bench, "kunde-a")
    lp.run_verify_bench(bench, "gross")

    assert gerufen[0]["restore_timeout"] == lp.VERIFY_RESTORE_TIMEOUT
    assert gerufen[1]["restore_timeout"] == 3 * STUNDE


def test_the_db_user_can_be_set_per_area(monkeypatch, tmp_path):
    """Existing configs keep "postgres"; one area may name its own role."""
    gerufen = []
    monkeypatch.setattr(
        lp, "_probe", lambda umgebung, stanza: gerufen.append(umgebung) or {}
    )
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    cert = tmp_path / "cert"
    cert.mkdir()
    for f in ("ca.crt", "client.crt", "client.key"):
        (cert / f).write_text("x")
    bench = dict(
        BENCH, cert_dir=str(cert), stanzas={"git": {"db_user": "forgejo"}}
    )

    lp.run_verify_bench(bench, "kunde-a")
    lp.run_verify_bench(bench, "git")

    assert gerufen[0]["db_user"] == "postgres"
    assert gerufen[1]["db_user"] == "forgejo"


@pytest.mark.parametrize("wert", ["", " ", "-c x", "a b", 5, None, True])
def test_an_invalid_db_user_is_a_config_error(monkeypatch, tmp_path, wert):
    gerufen = []
    monkeypatch.setattr(lp, "_probe", lambda u, s: gerufen.append(u) or {})
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    cert = tmp_path / "cert"
    cert.mkdir()
    for f in ("ca.crt", "client.crt", "client.key"):
        (cert / f).write_text("x")
    bench = dict(BENCH, cert_dir=str(cert), stanzas={"git": {"db_user": wert}})
    erg = lp.run_verify_bench(bench, "git")
    assert gerufen == []
    assert erg["result"] == "failed"
    assert "db_user" in erg["error"]


def _aufraeumen(docker):
    """Nur das Aufraeumen, ohne die Probe davor."""
    with mock.patch.object(lp, "_docker", docker):
        return lp._verify_cleanup("verify-kunde-abc", "verify_kunde_abc")


def test_the_containers_found_on_the_volume_are_the_ones_removed():
    """Nicht nur danach fragen - die gefundenen IDs muessen auch weg.

    Ohne das stuende ein namenloser Hilfscontainer weiter auf dem Volume, und
    `volume rm` scheiterte wie vor dem Fix.
    """
    docker = FakeDocker(
        antworten={("ps", "-aq"): (0, "c0ffee01\nbeef0002\n", "")}
    )
    assert _aufraeumen(docker) is None
    reihenfolge = [a[:2] for a in docker.aufrufe]
    rm = docker.aufrufe[reihenfolge.index(("rm", "-f"))]
    assert "c0ffee01" in rm and "beef0002" in rm, rm
    assert ("volume=verify_kunde_abc",) == tuple(
        x for x in docker.aufrufe[0] if x.startswith("volume=")
    )
    assert reihenfolge.index(("rm", "-f")) < reihenfolge.index(
        ("volume", "rm")
    )


def test_dockers_own_reason_stays_in_the_note():
    """'volume is in use' allein sagt nicht, WARUM der Container blieb."""
    docker = FakeDocker(
        volume_rm_rc=1,
        antworten={
            ("rm", "-f"): (
                1,
                "",
                "Error response from daemon: No such container: verify-kunde-abc\n"
                "Error response from daemon: cannot remove container "
                "c0ffee01: device or resource busy\n",
            )
        },
    )
    vermerk = _aufraeumen(docker)
    assert "device or resource busy" in vermerk
    assert "volume is in use" in vermerk
    # Laengst entfernte Namen sind normal und kein Befund.
    assert "No such container" not in vermerk


def test_a_failing_container_search_is_noted():
    docker = FakeDocker(
        antworten={
            ("ps", "-aq"): (1, "", "Cannot connect to the Docker daemon")
        }
    )
    assert "Cannot connect to the Docker daemon" in _aufraeumen(docker)


def test_a_cleanup_that_blows_up_is_noted_and_keeps_the_result(monkeypatch):
    docker = FakeDocker(
        antworten={
            ("volume", "rm"): lp.subprocess.TimeoutExpired(["docker"], 300)
        }
    )
    _probe_bis_zum_restore(monkeypatch, docker)
    erg = lp._probe(dict(UMGEBUNG), "kunde")
    assert erg["result"] == "passed", erg.get("error")
    assert "TimeoutExpired" in erg["cleanup_error"]


@pytest.mark.parametrize("wert", ["7200", -5, 0, True, None, 1.5])
def test_an_invalid_restore_timeout_is_a_config_error(
    monkeypatch, tmp_path, wert
):
    """Ein Tippfehler in der Konfiguration ist kein Zeitablauf.

    "7200" als Text knallte erst mitten im Restore als TypeError, ein negativer
    Wert sah aus wie ein echter Zeitablauf, 0/null fielen still auf den
    Standard zurueck.
    """
    gerufen = []
    monkeypatch.setattr(lp, "_probe", lambda u, s: gerufen.append(u) or {})
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    cert = tmp_path / "cert"
    cert.mkdir()
    for f in ("ca.crt", "client.crt", "client.key"):
        (cert / f).write_text("x")
    bench = dict(
        BENCH, cert_dir=str(cert), stanzas={"gross": {"restore_timeout": wert}}
    )
    erg = lp.run_verify_bench(bench, "gross")
    assert gerufen == []
    assert erg["result"] == "failed"
    assert "restore_timeout" in erg["error"]


VOR_TAGEN = lp.arrow.get(JETZT - 6 * 86400).isoformat()


def _volumes(namen, angelegt):
    return {
        ("volume", "ls"): (0, "".join(n + "\n" for n in namen), ""),
        ("volume", "inspect"): (
            0,
            "".join(f"{n} {angelegt[n]}\n" for n in namen),
            "",
        ),
    }


def test_old_leftovers_on_the_bench_are_reported(monkeypatch):
    """Ein hart abgebrochener Lauf raeumt nicht auf und vermerkt nichts.

    SIGKILL, OOM, Neustart: dann laeuft kein `finally`. Was liegenbleibt,
    meldet deshalb jede FOLGENDE Probe - solange, bis es weg ist.
    """
    junge = lp.arrow.get(JETZT - 1800).isoformat()  # laeuft parallel
    docker = FakeDocker(
        antworten=_volumes(
            [
                "verify_powerhouse_cicd_395f35dcd6",
                "verify_zebroodo_1234567890",
            ],
            {
                "verify_powerhouse_cicd_395f35dcd6": VOR_TAGEN,
                "verify_zebroodo_1234567890": junge,
            },
        )
    )
    _probe_bis_zum_restore(monkeypatch, docker)
    erg = lp._probe(dict(UMGEBUNG), "kunde")
    assert erg["leftovers"] == ["verify_powerhouse_cicd_395f35dcd6"]
    assert erg["result"] == "passed", erg.get("error")


def test_a_clean_bench_reports_no_leftovers(monkeypatch):
    _probe_bis_zum_restore(monkeypatch, FakeDocker())
    erg = lp._probe(dict(UMGEBUNG), "kunde")
    assert "leftovers" not in erg


def test_leftovers_are_only_reported_never_deleted(monkeypatch):
    docker = FakeDocker(
        antworten=_volumes(
            ["verify_alt_0000000001"], {"verify_alt_0000000001": VOR_TAGEN}
        )
    )
    _probe_bis_zum_restore(monkeypatch, docker)
    lp._probe(dict(UMGEBUNG), "kunde")
    assert not any(
        "verify_alt_0000000001" in a and a[0] in ("rm", "volume") and "rm" in a
        for a in docker.aufrufe
    ), docker.aufrufe


def test_the_bench_config_sets_a_generous_protocol_timeout():
    """Die Gegenstelle darf nicht nach 31 min aufgeben, waehrend gelesen wird.

    So brach die Bestandspruefung von powerhouse_cicd am 11. und 18.10.2026
    ab: "timeout after 1860000ms waiting for read" auf dem Repo-Host.
    """
    text = lp.bench_conf_text(BENCH, "kunde-a")
    assert f"protocol-timeout={lp.VERIFY_PROTOCOL_TIMEOUT}" in text
    assert lp.VERIFY_PROTOCOL_TIMEOUT > 1860


def test_the_protocol_timeout_can_be_set_per_area(monkeypatch, tmp_path):
    """Ueber stanzas wie restore_timeout - landet in der pgbackrest.conf."""
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    cert = tmp_path / "cert"
    cert.mkdir()
    for f in ("ca.crt", "client.crt", "client.key"):
        (cert / f).write_text("x")
    confs = []

    def docker(*args, **kw):
        for i, a in enumerate(args):
            if a == "-v" and args[i + 1].split(":")[1] == "/etc/pgbackrest":
                ordner = args[i + 1].split(":")[0]
                with open(f"{ordner}/pgbackrest.conf") as fh:
                    confs.append(fh.read())
        return mock.Mock(stdout="", stderr="", returncode=0)

    monkeypatch.setattr(lp, "_docker", docker)
    bench = dict(
        BENCH,
        cert_dir=str(cert),
        stanzas={"gross": {"protocol_timeout": 5 * STUNDE}},
    )
    lp.run_repo_verify_bench(bench, "kunde-a")
    lp.run_repo_verify_bench(bench, "gross")

    assert len(confs) == 2
    assert f"protocol-timeout={lp.VERIFY_PROTOCOL_TIMEOUT}" in confs[0]
    assert f"protocol-timeout={5 * STUNDE}" in confs[1]


def _confs_of_runs(monkeypatch, tmp_path, bench, *stanzas):
    """Run repo-verify for each area and return the pgbackrest.conf texts."""
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    cert = tmp_path / "cert"
    cert.mkdir()
    for f in ("ca.crt", "client.crt", "client.key"):
        (cert / f).write_text("x")
    confs = []

    def docker(*args, **kw):
        for i, a in enumerate(args):
            if a == "-v" and args[i + 1].split(":")[1] == "/etc/pgbackrest":
                ordner = args[i + 1].split(":")[0]
                with open(f"{ordner}/pgbackrest.conf") as fh:
                    confs.append(fh.read())
        return mock.Mock(stdout="", stderr="", returncode=0)

    monkeypatch.setattr(lp, "_docker", docker)
    bench = dict(bench, cert_dir=str(cert))
    ergebnisse = [lp.run_repo_verify_bench(bench, s) for s in stanzas]
    return confs, ergebnisse


def test_process_max_defaults_to_four():
    text = lp.bench_conf_text(BENCH, "kunde-a")
    assert f"process-max={lp.BENCH_PROCESS_MAX}" in text
    assert lp.BENCH_PROCESS_MAX == 4


def test_process_max_can_be_set_globally_and_per_area(monkeypatch, tmp_path):
    """Behind a slow link more parallel requests make verify faster."""
    bench = dict(
        BENCH,
        process_max=8,
        stanzas={"gross": {"process_max": 16}},
    )
    confs, _ = _confs_of_runs(monkeypatch, tmp_path, bench, "kunde-a", "gross")
    assert len(confs) == 2
    assert "process-max=8" in confs[0]
    assert "process-max=16" in confs[1]
    assert "process-max=4" not in "".join(confs)


@pytest.mark.parametrize("wert", ["16", 0, 1000, -1, True, None, 1.5])
def test_an_invalid_process_max_is_a_config_error(monkeypatch, tmp_path, wert):
    """Fails before docker runs, not as a start error of pgBackRest."""
    bench = dict(BENCH, stanzas={"gross": {"process_max": wert}})
    confs, (erg,) = _confs_of_runs(monkeypatch, tmp_path, bench, "gross")
    assert confs == []
    assert erg["result"] == "failed"
    assert "process_max" in erg["error"]


@pytest.mark.parametrize("wert", ["7200", 1800, 600, 0, True, None, 1.5])
def test_an_invalid_protocol_timeout_is_a_config_error(
    monkeypatch, tmp_path, wert
):
    """pgBackRest verlangt protocol-timeout > db-timeout (1800 s).

    Sonst stiege es erst im Container aus - als Bestand "nicht durchgelaufen",
    nicht als Fehler in der Konfiguration.
    """
    gerufen = []
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)
    monkeypatch.setattr(lp, "_docker", lambda *a, **kw: gerufen.append(a))
    cert = tmp_path / "cert"
    cert.mkdir()
    for f in ("ca.crt", "client.crt", "client.key"):
        (cert / f).write_text("x")
    bench = dict(
        BENCH,
        cert_dir=str(cert),
        stanzas={"gross": {"protocol_timeout": wert}},
    )
    erg = lp.run_repo_verify_bench(bench, "gross")
    assert gerufen == []
    assert erg["result"] == "failed"
    assert "protocol_timeout" in erg["error"]


def _repo_verify_docker_timeouts(monkeypatch, tmp_path):
    """Run repo-verify against a fake docker and record the verify timeout."""
    zeiten = []
    monkeypatch.setattr(lp.os, "chown", lambda *a, **kw: None)

    def docker(*args, **kw):
        if "verify" in args:
            zeiten.append(kw.get("timeout"))
        return mock.Mock(stdout=AUSGABE_SAUBER, stderr="", returncode=0)

    monkeypatch.setattr(lp, "_docker", docker)
    cert = tmp_path / "cert"
    cert.mkdir()
    for f in ("ca.crt", "client.crt", "client.key"):
        (cert / f).write_text("x")
    return zeiten, dict(BENCH, cert_dir=str(cert))


def test_repo_verify_uses_the_default_timeout(monkeypatch, tmp_path):
    """Without an entry an area keeps the former 4 h."""
    zeiten, bench = _repo_verify_docker_timeouts(monkeypatch, tmp_path)
    erg = lp.run_repo_verify_bench(bench, "kunde-a")
    assert erg["result"] == "passed"
    assert zeiten == [lp.REPO_VERIFY_TIMEOUT]
    assert lp.REPO_VERIFY_TIMEOUT == 4 * STUNDE


def test_the_repo_verify_timeout_can_be_set_per_area(monkeypatch, tmp_path):
    """A large area on a slow store needs longer than the others.

    In November 2026 one area took 14003 s on a NAS and then ran into the
    fixed 4 h. Only that area gets more time, the others keep the default.
    """
    zeiten, bench = _repo_verify_docker_timeouts(monkeypatch, tmp_path)
    bench["stanzas"] = {"gross": {"repo_verify_timeout": 8 * STUNDE}}
    lp.run_repo_verify_bench(bench, "kunde-a")
    lp.run_repo_verify_bench(bench, "gross")
    assert zeiten == [lp.REPO_VERIFY_TIMEOUT, 8 * STUNDE]


@pytest.mark.parametrize("wert", ["28800", 0, -1, True, None, 1.5])
def test_an_invalid_repo_verify_timeout_is_a_config_error(
    monkeypatch, tmp_path, wert
):
    """A typo must fail as a config error, not start a run of unknown length."""
    zeiten, bench = _repo_verify_docker_timeouts(monkeypatch, tmp_path)
    bench["stanzas"] = {"gross": {"repo_verify_timeout": wert}}
    erg = lp.run_repo_verify_bench(bench, "gross")
    assert zeiten == []
    assert erg["result"] == "failed"
    assert "repo_verify_timeout" in erg["error"]


_RM = ("rm", "-f")


def test_removal_already_in_progress_is_not_reported(monkeypatch):
    """Parallel laeuft das --rm des Containers und `rm -f` trifft darauf.

    Docker antwortet dann "removal of container ... is already in progress".
    Der Container ist gleich weg - das ist kein Cleanup-Fehler.
    """
    docker = FakeDocker(
        antworten={
            _RM: (
                1,
                "",
                "Error response from daemon: removal of container "
                "verify-kunde-x is already in progress",
            )
        }
    )
    _probe_bis_zum_restore(monkeypatch, docker)
    erg = lp._probe(dict(UMGEBUNG), "kunde")
    assert erg["result"] == "passed", erg.get("error")
    assert "cleanup_error" not in erg


def test_no_such_container_is_still_not_reported(monkeypatch):
    docker = FakeDocker(
        antworten={
            _RM: (
                1,
                "",
                "Error response from daemon: No such container: verify-kunde-x",
            )
        }
    )
    _probe_bis_zum_restore(monkeypatch, docker)
    erg = lp._probe(dict(UMGEBUNG), "kunde")
    assert "cleanup_error" not in erg


def test_a_real_container_removal_error_is_still_reported(monkeypatch):
    """Neben einer harmlosen Zeile bleibt eine echte sichtbar."""
    docker = FakeDocker(
        antworten={
            _RM: (
                1,
                "",
                "Error response from daemon: removal of container a is "
                "already in progress\n"
                "Error response from daemon: cannot remove container b: "
                "permission denied",
            )
        }
    )
    _probe_bis_zum_restore(monkeypatch, docker)
    erg = lp._probe(dict(UMGEBUNG), "kunde")
    assert "permission denied" in erg["cleanup_error"]
    assert "already in progress" not in erg["cleanup_error"]


def test_the_fresh_volume_is_chowned_by_number_not_by_name(monkeypatch):
    """16.11.2026: im Projektabbild ist die GID 999 schon systemd-journal.

    `groupadd -g 999 pgbackrest || true` legt dort keine Gruppe an, der
    Benutzer pgbackrest landet in systemd-journal - und `chown
    pgbackrest.pgbackrest` brach die Probe mit "invalid user" ab. Die Kennung
    999 ist die, auf die es ankommt (dieselbe wie die von postgres).
    """
    docker = FakeDocker()
    _probe_bis_zum_restore(monkeypatch, docker)

    lp._probe(dict(UMGEBUNG, run_user=None), "kunde")

    chowns = [a for a in docker.aufrufe if "chown" in a]
    assert chowns, docker.aufrufe
    assert f"{lp.PGBR_UID}:{lp.PGBR_UID}" in chowns[0]


# --- incremental mode -------------------------------------------------------
#
# On an append-only store behind a slow link a full verify reads the whole
# store every week, and the store only grows. The incremental mode reads each
# backup set once and checks the WAL chain by listing it.

SETS = ["20261101-020006F", "20261101-020006F_20261102-020004D"]


def _info_with_labels(*labels, start="000000010000000000000003"):
    return json.dumps(
        [
            {
                "db": [{"id": 1, "version": "17"}],
                "backup": [
                    {
                        "label": label,
                        "database": {"id": 1},
                        "archive": {"start": start},
                    }
                    for label in labels
                ],
            }
        ]
    )


def _listing(*segments, archive="17-1"):
    """repo-ls output with one WAL file per segment name."""
    eintraege = {archive: {"type": "path"}}
    for seg in segments:
        name = f"{archive}/{seg[:16]}/{seg}-{'a' * 40}.gz"
        eintraege[name] = {"type": "file", "size": 1, "time": 1}
    return json.dumps(eintraege)


CHAIN = _listing(
    "000000010000000000000003",
    "000000010000000000000004",
    "000000010000000000000005",
)


def _incremental(
    monkeypatch, tmp_path, labels=SETS, listing=CHAIN, per_set=None
):
    """Fake docker for the incremental mode; returns (bench, calls)."""
    _fake_bench_environment(monkeypatch, "")
    aufrufe = []
    per_set = per_set or {}

    def docker(*args, **kw):
        aufrufe.append((args, kw.get("timeout")))
        if "info" in args:
            return mock.Mock(stdout=_info_with_labels(*labels), stderr="")
        if "repo-ls" in args:
            return mock.Mock(stdout=listing, stderr="")
        label = args[args.index("--set") + 1]
        antwort = per_set.get(label, AUSGABE_SAUBER)
        if isinstance(antwort, Exception):
            raise antwort
        return mock.Mock(stdout=antwort, stderr="")

    monkeypatch.setattr(lp, "_docker", docker)
    bench = dict(
        BENCH_S3,
        store="zweitbestand",
        repo_verify_mode="incremental",
        repo_verify_state=str(tmp_path / "state.json"),
    )
    return bench, aufrufe


def _verified_sets(aufrufe):
    return [a[a.index("--set") + 1] for a, _ in aufrufe if "--set" in a]


def test_an_unknown_mode_is_a_config_error(monkeypatch):
    _fake_bench_environment(monkeypatch, AUSGABE_SAUBER)
    e = lp.run_repo_verify_bench(
        dict(BENCH_S3, repo_verify_mode="schnell"), "kunde-a"
    )
    assert e["result"] == "failed"
    assert "repo_verify_mode" in e["error"]


def test_the_incremental_mode_needs_a_state_file(monkeypatch):
    _fake_bench_environment(monkeypatch, AUSGABE_SAUBER)
    e = lp.run_repo_verify_bench(
        dict(BENCH_S3, repo_verify_mode="incremental"), "kunde-a"
    )
    assert e["result"] == "failed"
    assert "repo_verify_state" in e["error"]


def test_the_full_mode_stays_the_default(monkeypatch):
    gerufen = []
    _fake_bench_environment(monkeypatch, AUSGABE_SAUBER)
    monkeypatch.setattr(
        lp,
        "_docker",
        lambda *a, **kw: gerufen.append(a)
        or mock.Mock(stdout=AUSGABE_SAUBER, stderr=""),
    )
    e = lp.run_repo_verify_bench(dict(BENCH_S3), "kunde-a")
    assert e["result"] == "passed"
    assert "mode" not in e
    assert not any("--set" in a for a in gerufen)


def test_the_first_run_verifies_every_set(monkeypatch, tmp_path):
    bench, aufrufe = _incremental(monkeypatch, tmp_path)
    e = lp.run_repo_verify_bench(bench, "kunde-a")
    assert e["result"] == "passed", e
    assert _verified_sets(aufrufe) == SETS
    assert e["sets_verified"] == SETS
    assert e["sets_total"] == 2
    assert e["wal_gaps"] == 0
    assert e["wal_gaps_after_backup"] == 0
    zustand = json.loads((tmp_path / "state.json").read_text())
    assert set(zustand["zweitbestand"]["kunde-a"]["verified"]) == set(SETS)


def test_the_next_run_reads_only_new_sets(monkeypatch, tmp_path):
    bench, _ = _incremental(monkeypatch, tmp_path)
    lp.run_repo_verify_bench(bench, "kunde-a")

    neu = "20261101-020006F_20261103-020003D"
    bench, aufrufe = _incremental(monkeypatch, tmp_path, labels=SETS + [neu])
    e = lp.run_repo_verify_bench(bench, "kunde-a")
    assert e["result"] == "passed"
    assert _verified_sets(aufrufe) == [neu]
    assert e["sets_total"] == 3


def test_nothing_new_still_checks_the_wal_chain(monkeypatch, tmp_path):
    bench, _ = _incremental(monkeypatch, tmp_path)
    lp.run_repo_verify_bench(bench, "kunde-a")
    luecke = _listing("000000010000000000000003", "000000010000000000000005")
    bench, aufrufe = _incremental(monkeypatch, tmp_path, listing=luecke)
    e = lp.run_repo_verify_bench(bench, "kunde-a")
    assert _verified_sets(aufrufe) == []
    assert e["wal_gaps"] == 1
    assert e["wal_gaps_after_backup"] == 1


def test_the_incremental_mode_keeps_a_side_branch_apart(monkeypatch, tmp_path):
    """Same judgement as the full mode, from the archive listing."""
    listing = _listing(
        "000000010000000000000003",
        "000000010000000000000004",
        "000000010000000000000005",
        "000000020000000000000004",
        "000000020000000000000005",
    )
    bench, _ = _incremental(monkeypatch, tmp_path, listing=listing)
    e = lp.run_repo_verify_bench(bench, "kunde-a")
    assert e["result"] == "passed", e
    assert e["wal_gaps"] == 0
    assert e["wal_gaps_after_backup"] == 0
    assert e["wal_timeline_switches"] == [
        {
            "archive": "17-1",
            "timeline": "00000002",
            "von": "000000020000000000000004",
            "bis": "000000020000000000000005",
        }
    ]


def test_the_incremental_mode_sees_a_gap_at_the_switch(monkeypatch, tmp_path):
    listing = _listing(
        "000000010000000000000003",
        "000000010000000000000004",
        "000000020000000000000007",
    )
    bench, _ = _incremental(monkeypatch, tmp_path, listing=listing)
    e = lp.run_repo_verify_bench(bench, "kunde-a")
    assert e["wal_gaps"] == 1
    assert e["wal_gaps_after_backup"] == 1


def test_the_incremental_mode_counts_a_gap_beside_a_side_branch(
    monkeypatch, tmp_path
):
    listing = _listing(
        "000000010000000000000003",
        "000000010000000000000005",
        "000000020000000000000004",
    )
    bench, _ = _incremental(monkeypatch, tmp_path, listing=listing)
    e = lp.run_repo_verify_bench(bench, "kunde-a")
    assert e["wal_gaps"] == 1
    assert e["wal_gaps_after_backup"] == 1
    assert len(e["wal_timeline_switches"]) == 1


def test_a_failed_set_is_not_remembered(monkeypatch, tmp_path):
    bench, _ = _incremental(
        monkeypatch, tmp_path, per_set={SETS[0]: AUSGABE_KAPUTT}
    )
    e = lp.run_repo_verify_bench(bench, "kunde-a")
    assert e["result"] == "failed"
    assert e["sets_failed"] == [SETS[0]]
    assert e["sets_verified"] == [SETS[1]]
    assert "No usable backup.info" in e["error"]

    # Next run: the failed set is read again.
    bench, aufrufe = _incremental(monkeypatch, tmp_path)
    lp.run_repo_verify_bench(bench, "kunde-a")
    assert _verified_sets(aufrufe) == [SETS[0]]


def test_an_aborted_set_fails_and_is_read_again(monkeypatch, tmp_path):
    bench, _ = _incremental(
        monkeypatch, tmp_path, per_set={SETS[1]: AUSGABE_ABGEBROCHEN}
    )
    e = lp.run_repo_verify_bench(bench, "kunde-a")
    assert e["result"] == "failed"
    assert e["sets_failed"] == [SETS[1]]
    assert "nicht durchgelaufen" in e["error"]


def test_a_docker_error_on_one_set_does_not_stop_the_others(
    monkeypatch, tmp_path
):
    bench, _ = _incremental(
        monkeypatch,
        tmp_path,
        per_set={SETS[0]: lp.VerifyFailed("rc=56 not a valid backup label")},
    )
    e = lp.run_repo_verify_bench(bench, "kunde-a")
    assert e["result"] == "failed"
    assert e["sets_failed"] == [SETS[0]]
    assert e["sets_verified"] == [SETS[1]]


def test_a_timeout_keeps_the_progress(monkeypatch, tmp_path):
    """Hitting the limit fails the run, but the next one continues."""
    bench, _ = _incremental(
        monkeypatch,
        tmp_path,
        per_set={SETS[1]: lp.subprocess.TimeoutExpired(["docker"], 1)},
    )
    e = lp.run_repo_verify_bench(bench, "kunde-a")
    assert e["result"] == "failed"
    assert e["sets_verified"] == [SETS[0]]
    assert e["sets_open"] == [SETS[1]]
    assert "Zeitlimit" in e["error"]

    bench, aufrufe = _incremental(monkeypatch, tmp_path)
    e = lp.run_repo_verify_bench(bench, "kunde-a")
    assert e["result"] == "passed"
    assert _verified_sets(aufrufe) == [SETS[1]]


def test_each_set_gets_only_the_remaining_time(monkeypatch, tmp_path):
    uhr = iter([0, 0, 100, 100, 100, 100])
    monkeypatch.setattr(lp.time, "monotonic", lambda: next(uhr))
    bench, aufrufe = _incremental(monkeypatch, tmp_path)
    bench["repo_verify_timeout"] = 1000
    lp.run_repo_verify_bench(bench, "kunde-a")
    zeiten = [t for a, t in aufrufe if "--set" in a]
    assert zeiten == [1000, 900]


def test_expired_sets_drop_out_of_the_state(monkeypatch, tmp_path):
    bench, _ = _incremental(monkeypatch, tmp_path)
    lp.run_repo_verify_bench(bench, "kunde-a")
    bench, _ = _incremental(monkeypatch, tmp_path, labels=SETS[1:])
    lp.run_repo_verify_bench(bench, "kunde-a")
    zustand = json.loads((tmp_path / "state.json").read_text())
    assert list(zustand["zweitbestand"]["kunde-a"]["verified"]) == SETS[1:]


def test_areas_and_stores_share_one_state_file(monkeypatch, tmp_path):
    bench, _ = _incremental(monkeypatch, tmp_path)
    lp.run_repo_verify_bench(bench, "kunde-a")
    lp.run_repo_verify_bench(bench, "kunde-b")
    lp.run_repo_verify_bench(dict(bench, store="erstbestand"), "kunde-a")
    zustand = json.loads((tmp_path / "state.json").read_text())
    assert set(zustand) == {"zweitbestand", "erstbestand"}
    assert set(zustand["zweitbestand"]) == {"kunde-a", "kunde-b"}


def test_an_unreadable_state_file_fails_instead_of_starting_over(
    monkeypatch, tmp_path
):
    bench, aufrufe = _incremental(monkeypatch, tmp_path)
    (tmp_path / "state.json").write_text("{kaputt")
    e = lp.run_repo_verify_bench(bench, "kunde-a")
    assert e["result"] == "failed"
    assert "repo_verify_state" in e["error"]
    assert _verified_sets(aufrufe) == []


def test_wal_ranges_follow_the_log_file_boundary():
    """...00FF is followed by the next log file's ...0000 (16 MiB segments)."""
    liste = json.loads(
        _listing(
            "0000000100000001000000FE",
            "0000000100000001000000FF",
            "000000010000000200000000",
        )
    )
    bereiche, meldungen = lp._wal_ranges_from_listing(
        liste, lp.WAL_SEGMENT_SIZE
    )
    assert meldungen == []
    assert bereiche == [
        {
            "archive": "17-1",
            "von": "0000000100000001000000FE",
            "bis": "000000010000000200000000",
        }
    ]


def test_a_larger_segment_size_wraps_earlier():
    """With 64 MiB segments a log file holds 0x40 of them."""
    liste = json.loads(
        _listing("00000001000000010000003F", "000000010000000200000000")
    )
    bereiche, _ = lp._wal_ranges_from_listing(liste, 64 * 1024 * 1024)
    assert len(bereiche) == 1


def test_a_timeline_switch_starts_a_new_range():
    liste = json.loads(
        _listing("000000010000000000000005", "000000020000000000000006")
    )
    bereiche, _ = lp._wal_ranges_from_listing(liste, lp.WAL_SEGMENT_SIZE)
    assert len(bereiche) == 2


def test_a_duplicate_segment_is_a_defect_and_a_gap():
    """Like pgBackRest: two copies of one segment count as missing."""
    liste = json.loads(CHAIN)
    liste["17-1/0000000100000000/000000010000000000000004-" + "b" * 40] = {
        "type": "file"
    }
    bereiche, meldungen = lp._wal_ranges_from_listing(
        liste, lp.WAL_SEGMENT_SIZE
    )
    assert len(bereiche) == 2
    assert "doppeltes WAL-Segment 000000010000000000000004" in meldungen[0]


def test_an_interrupted_upload_leftover_is_not_a_duplicate():
    """A `.pgbackrest.tmp` beside the real file is ignored, like pgBackRest.

    An upload that breaks off leaves the temp object behind; on a store with
    object lock it cannot be removed, so it stays next to the finished file.
    """
    liste = json.loads(CHAIN)
    liste[
        "17-1/0000000100000000/000000010000000000000004-"
        + "a" * 40
        + ".gz.pgbackrest.tmp"
    ] = {"type": "file"}
    bereiche, meldungen = lp._wal_ranges_from_listing(
        liste, lp.WAL_SEGMENT_SIZE
    )
    assert meldungen == []
    assert len(bereiche) == 1


def test_a_duplicate_segment_fails_the_run(monkeypatch, tmp_path):
    liste = json.loads(CHAIN)
    liste["17-1/0000000100000000/000000010000000000000004-" + "b" * 40] = {
        "type": "file"
    }
    bench, _ = _incremental(monkeypatch, tmp_path, listing=json.dumps(liste))
    e = lp.run_repo_verify_bench(bench, "kunde-a")
    assert e["result"] == "failed"
    assert "doppeltes WAL-Segment" in e["error"]


def test_archive_ids_are_kept_apart_and_other_files_ignored():
    liste = json.loads(CHAIN)
    liste.update(
        json.loads(_listing("000000020000000000000030", archive="18-2"))
    )
    liste["archive.info"] = {"type": "file"}
    liste["17-1/0000000100000000/000000010000000000000003.00000028.backup"] = {
        "type": "file"
    }
    bereiche, _ = lp._wal_ranges_from_listing(liste, lp.WAL_SEGMENT_SIZE)
    assert [b["archive"] for b in bereiche] == ["17-1", "18-2"]


@pytest.mark.parametrize("wert", [0, 3, True, "16M", 2**33])
def test_an_invalid_wal_segment_size_is_named(wert):
    with pytest.raises(lp.VerifyFailed, match="wal_segment_size"):
        lp._wal_segment_size({"wal_segment_size": wert}, "kunde-a")


def _docker_with_hanging_verify(monkeypatch, stop_rc=0, kill_rc=0):
    """Fake docker whose `verify` runs into the time limit.

    Records every call. `stop`/`kill` answer with the given return codes.
    """
    _fake_bench_environment(monkeypatch, "")
    aufrufe = []

    def docker(*args, **kw):
        aufrufe.append(args)
        if args[0] == "stop":
            return mock.Mock(stdout="", stderr="stop hing", returncode=stop_rc)
        if args[0] == "kill":
            return mock.Mock(stdout="", stderr="kill hing", returncode=kill_rc)
        if "info" in args:
            return mock.Mock(stdout=_info_with_labels(*SETS), stderr="")
        if "repo-ls" in args:
            return mock.Mock(stdout=CHAIN, stderr="")
        if "verify" in args:
            raise lp.subprocess.TimeoutExpired(["docker"], kw.get("timeout"))
        return mock.Mock(stdout="", stderr="", returncode=0)

    monkeypatch.setattr(lp, "_docker", docker)
    return aufrufe


def _run_names(aufrufe):
    return [a[a.index("--name") + 1] for a in aufrufe if a[0] == "run"]


def test_a_timeout_stops_the_verify_container(monkeypatch):
    """The time limit must end the container, not only the docker client.

    Without the stop the container ran on for hours after the limit and kept
    the bench's memory busy.
    """
    aufrufe = _docker_with_hanging_verify(monkeypatch)
    e = lp.run_repo_verify_bench(
        dict(BENCH_S3, repo_verify_timeout=60), "kunde-a"
    )
    namen = _run_names(aufrufe)
    assert len(namen) == 1 and namen[0].startswith("repo-verify-kunde-a-")
    assert ("stop", "-t", str(lp.CONTAINER_STOP_GRACE), namen[0]) in aufrufe
    assert not any(a[0] == "kill" for a in aufrufe)
    assert e["result"] == "failed"
    assert "Zeitlimit 60s erreicht" in e["error"]
    assert "Pruefcontainer gestoppt" in e["error"]
    assert "cleanup_error" not in e


def test_a_failed_stop_falls_back_to_kill(monkeypatch):
    aufrufe = _docker_with_hanging_verify(monkeypatch, stop_rc=1)
    e = lp.run_repo_verify_bench(dict(BENCH_S3), "kunde-a")
    (name,) = _run_names(aufrufe)
    assert ("kill", name) in aufrufe
    assert e["result"] == "failed"
    assert "cleanup_error" not in e


def test_a_container_that_survives_is_reported(monkeypatch):
    """If neither stop nor kill works, the result must say so."""
    aufrufe = _docker_with_hanging_verify(monkeypatch, stop_rc=1, kill_rc=1)
    e = lp.run_repo_verify_bench(dict(BENCH_S3), "kunde-a")
    (name,) = _run_names(aufrufe)
    assert e["result"] == "failed"
    assert "NICHT sicher gestoppt" in e["error"]
    assert f"Container {name} nicht gestoppt" in e["cleanup_error"]


def test_an_already_stopped_container_is_no_finding(monkeypatch):
    """`No such container` means --rm was faster - nothing is left over."""
    _docker_with_hanging_verify(monkeypatch)
    antworten = iter(
        [
            mock.Mock(
                stdout="", stderr="Error: No such container: x", returncode=1
            ),
        ]
    )
    original = lp._docker

    def docker(*args, **kw):
        if args[0] == "stop":
            return next(antworten)
        return original(*args, **kw)

    monkeypatch.setattr(lp, "_docker", docker)
    e = lp.run_repo_verify_bench(dict(BENCH_S3), "kunde-a")
    assert "cleanup_error" not in e
    assert "Pruefcontainer gestoppt" in e["error"]


def test_the_incremental_mode_stops_the_set_container(monkeypatch, tmp_path):
    aufrufe = _docker_with_hanging_verify(monkeypatch)
    bench = dict(
        BENCH_S3,
        store="zweitbestand",
        repo_verify_mode="incremental",
        repo_verify_state=str(tmp_path / "state.json"),
    )
    e = lp.run_repo_verify_bench(bench, "kunde-a")
    namen = _run_names(aufrufe)
    gestoppt = [a[-1] for a in aufrufe if a[0] == "stop"]
    verify_namen = [
        n
        for n, a in zip(namen, [a for a in aufrufe if a[0] == "run"])
        if "verify" in a
    ]
    assert gestoppt == verify_namen[:1]
    assert len(set(namen)) == len(namen), "every call needs its own name"
    assert e["result"] == "failed"
    assert e["sets_open"] == SETS


def test_each_run_gets_its_own_container_names(monkeypatch):
    aufrufe = _docker_with_hanging_verify(monkeypatch)
    lp.run_repo_verify_bench(dict(BENCH_S3), "kunde-a")
    lp.run_repo_verify_bench(dict(BENCH_S3), "kunde-a")
    erster, zweiter = _run_names(aufrufe)
    assert erster != zweiter


# --------------------------------------------------------------------------- #
# Proof file per area, written as soon as the area ends                        #
# --------------------------------------------------------------------------- #
#
# Without --stanza both bench commands check the areas one after the other. The
# monitoring reads the proof files; if they appear only after the last area, a
# failed area is reported hours late.


def _two_area_run(tmp_path, monkeypatch, runner_name, command, suffix):
    from click.testing import CliRunner

    ziel = tmp_path / "ergebnisse"
    beim_start = {}

    def lauf(bench, stanza):
        beim_start[stanza] = sorted(p.name for p in ziel.glob("*.json"))
        return {
            "area": stanza,
            "store": "erstbestand",
            "result": "failed" if stanza == "a-kaputt" else "passed",
            "error": "Zeitlimit 10s erreicht",
            "backup": "b",
            "rows": 1,
            "table": "t",
            "seconds": 1,
        }

    monkeypatch.setattr(lp, runner_name, lauf)
    conf = tmp_path / "bench.json"
    conf.write_text(json.dumps({"stanzas": {"a-kaputt": {}, "b-heil": {}}}))
    result = CliRunner().invoke(
        command,
        ["--bench-config", str(conf), "--report-to", str(ziel)],
        obj=FakeConfig(),
    )
    return result, ziel, beim_start, suffix


@pytest.mark.parametrize(
    "runner_name, command_name, suffix",
    [
        ("run_repo_verify_bench", "pgbackrest_repo_verify", "-repo-"),
        ("run_verify_bench", "pgbackrest_verify", "-"),
    ],
)
def test_the_proof_file_is_written_before_the_next_area_starts(
    tmp_path, monkeypatch, runner_name, command_name, suffix
):
    result, ziel, beim_start, suffix = _two_area_run(
        tmp_path, monkeypatch, runner_name, getattr(lp, command_name), suffix
    )

    # The failed first area is on disk before the second area begins.
    assert beim_start["a-kaputt"] == []
    assert len(beim_start["b-heil"]) == 1, beim_start
    assert beim_start["b-heil"][0].startswith("a-kaputt-erstbestand" + suffix)

    # File name, content and exit code stay as before.
    namen = sorted(p.name for p in ziel.glob("*.json"))
    assert len(namen) == 2, namen
    assert all(
        re.fullmatch(
            rf"(a-kaputt|b-heil)-erstbestand{re.escape(suffix)}"
            r"\d{8}T\d{6}Z\.json",
            n,
        )
        for n in namen
    ), namen
    inhalt = json.loads((ziel / namen[0]).read_text())
    assert inhalt["area"] == "a-kaputt"
    assert inhalt["result"] == "failed"
    assert result.exit_code == 1, result.output
    # The console line of the first area comes before that of the second.
    assert result.output.index("a-kaputt") < result.output.index("b-heil")


# --------------------------------------------------------------------------- #
# Encrypted repository: the containers of the drill need the passphrase        #
# --------------------------------------------------------------------------- #

CIPHER = "PGBACKREST_REPO1_CIPHER_PASS"


def _verify_with_passphrase(monkeypatch, value):
    """Run `run_verify` with a probe of two docker calls; return those calls."""
    compose = json.loads(json.dumps(COMPOSE))
    if value is not None:
        compose["services"]["pgbackrest"]["environment"] = {CIPHER: value}
    monkeypatch.delenv(CIPHER, raising=False)
    monkeypatch.setattr(lp, "_compose_config", lambda config: compose)
    monkeypatch.setattr(lp, "_verify_repo_is_local", lambda config: True)
    monkeypatch.setattr(lp, "_repo_volume_from_container", lambda config: None)
    calls = []

    def fake_run(cmd, **kw):
        calls.append((cmd, kw.get("env")))
        return mock.Mock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(lp.subprocess, "run", fake_run)

    def probe(environment, stanza):
        lp._docker("volume", "create", "scratch")
        lp._docker("run", "--rm", "image", "pgbackrest", "info")
        return {"result": "passed"}

    monkeypatch.setattr(lp, "_probe", probe)
    assert lp.run_verify(FakeConfig(), "main")["result"] == "passed"
    return calls


def test_the_passphrase_is_handed_on_by_name_only(monkeypatch):
    """The process list of the host must not show the passphrase."""
    (volume, volume_env), (run, run_env) = _verify_with_passphrase(
        monkeypatch, "geheim"
    )
    assert run[:4] == ["docker", "run", "-e", CIPHER]
    assert run_env[CIPHER] == "geheim"
    assert "PATH" in run_env, "docker still needs its normal environment"
    assert not any("geheim" in arg for arg in run + volume)
    assert volume == ["docker", "volume", "create", "scratch"]
    assert volume_env is None


def test_a_dollar_in_the_passphrase_is_unescaped(monkeypatch):
    """`docker compose config` prints a literal dollar as "$$"."""
    calls = _verify_with_passphrase(monkeypatch, "a$$b")
    assert calls[1][1][CIPHER] == "a$b"


def test_an_unencrypted_repository_changes_nothing(monkeypatch):
    calls = _verify_with_passphrase(monkeypatch, None)
    assert calls[1] == (
        ["docker", "run", "--rm", "image", "pgbackrest", "info"],
        None,
    )


def test_the_passphrase_does_not_outlive_the_verify(monkeypatch):
    """The bench checks foreign areas with passphrases of their own. A value
    left behind would override what their configuration says."""
    calls = _verify_with_passphrase(monkeypatch, "geheim")
    assert CIPHER not in lp.os.environ
    lp._docker("run", "--rm", "image")
    assert calls[-1] == (["docker", "run", "--rm", "image"], None)
