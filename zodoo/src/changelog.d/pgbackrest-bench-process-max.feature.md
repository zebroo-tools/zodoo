`odoo pgbackrest repo-verify` / `verify` mit `--bench-config`: Die Zahl der parallelen pgBackRest-Prozesse des Prüfstands ist einstellbar.

- **Warum:** Bisher stand `process-max=4` fest in der pgbackrest.conf des Prüfstands. Hinter einer Verbindung mit hoher Latenz (NAS hinter VPN) begrenzt die Zahl gleichzeitiger Anfragen die Prüfung, nicht die Bandbreite. Ein Sicherungssatz brauchte mit 4 Prozessen 499 s, mit 16 Prozessen 164 s, bei denselben 440 MB.
- **Jetzt:** `process_max` lässt sich global in der Bench-Config oder je Bereich in `stanzas` setzen. Ohne Angabe bleibt es bei 4. Erlaubt sind ganze Zahlen von 1 bis 999, sonst fällt der Bereich sofort mit „process_max … ungueltig“ durch.

Zum Testen auf dem Prüfstand: `"process_max": 16` in die Bench-Config des langsamen Bestands schreiben und `odoo pgbackrest repo-verify --bench-config <datei> --stanza <bereich>` starten. Erwartet wird dasselbe Urteil in deutlich kürzerer Zeit.
