`odoo pgbackrest verify` mit `--bench-config`: Die Rolle, mit der die Rückspielprobe die zurückgespielte Datenbank liest, ist je Bereich einstellbar.

- **Warum:** Die Probe fragte fest mit `psql -U postgres`. Ein Cluster, der mit `POSTGRES_USER=<name>` angelegt wurde, hat keine Rolle `postgres`. Das Zurückspielen klappte, die Probe scheiterte aber mit `role "postgres" does not exist`.
- **Jetzt:** `db_user` lässt sich je Bereich in `stanzas` setzen. Ohne Angabe bleibt es bei `postgres`. Ein leerer Wert, Leerzeichen oder ein führendes `-` lassen den Bereich sofort mit „db_user … ungueltig“ durchfallen.

Zum Testen auf dem Prüfstand: `"db_user": "<rolle>"` beim betroffenen Bereich in `stanzas` eintragen und `odoo pgbackrest verify --bench-config <datei> --stanza <bereich>` starten. Erwartet wird `passed` mit Datenbank, Tabelle und Zeilenzahl im Ergebnis.
