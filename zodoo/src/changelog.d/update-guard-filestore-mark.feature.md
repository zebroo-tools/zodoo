Der Update-Guard setzt beim Rollback jetzt auch den Filestore zurück.

Mit `PGBR_GUARD_UPDATE=1` legt `odoo update` direkt nach dem Restore-Point eine
Hardlink-Kopie des Filestores an (`.<db>.mark-<marker>` neben
`filestore/<db>`). Die Ausgabe zeigt dazu die Zeile `Filestore mark set: …`.
Scheitert das Update und wird mit `odoo pgbackrest restore --target-name
<marker>` zurückgerollt, tauscht zodoo nach dem DB-Restore die Marke gegen den
aktuellen Filestore. Bisher sprang nur die Datenbank zurück, danach fehlten
Anhänge und andere lagen verwaist im Filestore.

Worauf achten: Der verworfene Filestore bleibt als `.<db>.failed-<marker>`
liegen und wird wie die Marke beim nächsten erfolgreichen Update entfernt.
Fehlt die Marke, meldet der Restore in Rot `FILESTORE NOT REWOUND`.
