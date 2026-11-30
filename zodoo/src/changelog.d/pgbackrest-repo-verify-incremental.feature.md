`odoo pgbackrest repo-verify` kann einen Bestand jetzt inkrementell pruefen.

Bisher liest repo-verify bei jedem Lauf den ganzen Bestand. Auf einem Speicher, der nur waechst (Object Lock, nichts wird geloescht) und hinter einer langsamen Leitung steht, wird der Lauf so jede Woche laenger, bis er nicht mehr in die Nacht passt und am Zeitlimit scheitert -- obwohl an den Sicherungen nichts kaputt ist.

Neu in der Bench-Konfiguration (global oder je Bereich in `stanzas`):

- `repo_verify_mode`: `full` (Standard, wie bisher) oder `incremental`.
- `repo_verify_state`: Pfad einer JSON-Datei, in der sich der Pruefstand merkt, welche Sicherungen schon bestanden haben. Pflicht fuer `incremental`.
- `wal_segment_size`: nur noetig, wenn ein Cluster nicht mit 16 MiB WAL-Segmenten laeuft.

Im Modus `incremental` laeuft fuer jede noch nicht gepruefte Sicherung `pgbackrest verify --set <label>`. Das liest die Dateien der Sicherung, die von ihr referenzierten Dateien aelterer Sicherungen und das WAL, das sie zum Hochfahren braucht. Bestanden wird sofort gemerkt; laeuft das Zeitlimit ab, macht der naechste Lauf dort weiter. Die WAL-Kette dazwischen wird per `repo-ls` auf Luecken und doppelte Segmente geprueft, aber nicht gelesen. Bitfaeule in schon gepruefte Dateien muss der Speicher selbst finden (z. B. ZFS-Scrub).

Zum Testen: in einer Bench-Config `"repo_verify_mode": "incremental"` und `"repo_verify_state": "/var/lib/pgbr-bench/repo-verify-state.json"` setzen und `odoo pgbackrest repo-verify --bench-config <datei>` zweimal laufen lassen. Der erste Lauf prueft alle Sicherungen, der zweite nur neue (Ausgabe "inkrementell: 0 neue Sicherung(en) geprueft"). Das Ergebnis-JSON traegt `mode`, `sets_verified`, `sets_failed`, `sets_open` und `sets_total`; `wal_gaps` und `wal_gaps_after_backup` bleiben wie bisher.
