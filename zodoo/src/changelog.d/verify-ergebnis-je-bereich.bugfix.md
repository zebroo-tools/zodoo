`odoo pgbackrest repo-verify` / `verify` mit `--bench-config`: Die Ergebnisdatei jedes Bereichs wird jetzt sofort nach dessen Ende geschrieben, nicht erst nach dem letzten Bereich.

- **Vorher:** Ohne `--stanza` liefen alle Bereiche nacheinander, und `--report-to` schrieb die Dateien erst ganz am Ende. Ein gescheiterter Bereich (z. B. Zeitlimit erreicht) kam deshalb erst Stunden später im Monitoring an, sobald alle folgenden Bereiche fertig waren.
- **Jetzt:** Datei und Konsolenzeile eines Bereichs erscheinen, bevor der nächste Bereich beginnt. Dateiname, Inhalt und Exit-Code bleiben unverändert.

Zum Testen: `odoo pgbackrest repo-verify --bench-config <config.json> --report-to <ordner>` ohne `--stanza` starten. Nach dem ersten Bereich liegt dessen Datei schon im Ordner, während der zweite noch läuft.
