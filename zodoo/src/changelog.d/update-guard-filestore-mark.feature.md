Der Update-Guard setzt beim Rollback jetzt auch den Filestore zurück.

Mit `PGBR_GUARD_UPDATE=1` legt `odoo update` direkt nach dem Restore-Point eine
Hardlink-Kopie des Filestores an (`.<db>.mark-<marker>` neben
`filestore/<db>`). Die Ausgabe zeigt dazu die Zeile `Filestore mark set: …`.
Scheitert das Update, wird zurückgerollt: interaktiv über die Rückfrage nach
dem fehlgeschlagenen Update, nicht-interaktiv (z. B. zCloud-Autoupdate) mit
`odoo -f pgbackrest restore --target-name <marker>`. Nach dem DB-Restore tauscht
zodoo die Marke gegen den aktuellen Filestore. Bisher sprang nur die Datenbank
zurück, danach fehlten Anhänge und andere lagen verwaist im Filestore.

Worauf achten:

- Erfolgreicher Rollback: grüne Zeile `Filestore rewound to '<marker>'`. Der
  verworfene Filestore bleibt als `.<db>.failed-<marker>` liegen.
- Nach dem nächsten erfolgreichen Update meldet zodoo `Removed filestore mark …`
  und entfernt Marke und `.failed-`-Kopie.
- Ohne Marke läuft das Update normal weiter und warnt gelb (`DATABASE ONLY`).
  Das ist kein Fehler, sondern betrifft Projekte mit Standard-Image
  (`ODOO_STANDARD_IMAGE=1`, Filestore im Named Volume), einen alten geteilten
  Filestore per Symlink (abhelfen mit `odoo filestore unshare`) und Dateisysteme
  ohne Hardlinks. Ein Rollback setzt dann nur die Datenbank zurück und meldet
  rot `FILESTORE NOT REWOUND`.
- Restores per `--target-time` oder auf ein Backup lassen den Filestore
  unverändert.
- `odoo filestore dedup` überspringt jetzt Verzeichnisse, deren Name mit einem
  Punkt beginnt (die Marken).
