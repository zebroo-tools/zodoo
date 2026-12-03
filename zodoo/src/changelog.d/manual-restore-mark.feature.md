Neu: `odoo pgbackrest mark [NAME]` markiert den aktuellen Stand einer Instanz,
`odoo pgbackrest marks [--json]` listet die Marken.

Eine Marke ist dasselbe wie die Sicherung des Update-Guards, nur von Hand
gesetzt: Web, Cron und Queue halten ein paar Sekunden an, zodoo setzt einen
Restore-Point und eine Hardlink-Marke des Filestores. Zurück geht es mit
`odoo -f pgbackrest restore --target-name <name>`; Datenbank und Filestore
springen gemeinsam zurück.

Worauf achten:

- Ausgabe `pgBackRest mark set: <name>`. Ohne Filestore-Marke (z. B.
  Standard-Image, Filestore im Named Volume) folgt rot `DATABASE ONLY`.
- Ohne Backup im Repository bricht `mark` ab. Namen mit `pre_update_` sind dem
  Update-Guard vorbehalten.
- Der Rücksprung startet vom Backup, das beim Markieren das neueste war, auch
  wenn inzwischen neuere Backups gelaufen sind.
- Nach dem Rücksprung bleibt die Marke erhalten (ein zweiter Rücksprung geht);
  später gesetzte Marken sind nicht mehr erreichbar und werden gelb gemeldet
  und entfernt.
- Ein erfolgreiches Update entfernt jetzt nur noch die Marken des Update-Guards,
  nicht die von Hand gesetzten.
