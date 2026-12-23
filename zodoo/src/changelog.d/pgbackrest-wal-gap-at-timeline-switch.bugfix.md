`odoo pgbackrest repo-verify` meldet fehlendes WAL rund um einen Zeitlinienwechsel wieder als Lücke. Seit der Zählung je Zeitlinie blieben drei Fälle ohne Alarm: Es fehlt WAL genau am Wechsel, auf der neuen Zeitlinie vor ihrer ersten Sicherung oder am Anfang ihrer ältesten Sicherung.

`wal_gaps_after_backup` zählt jetzt ab der ältesten Sicherung, von der eine Wiederherstellung dorthin führt, auch wenn sie auf einer älteren Zeitlinie liegt. Ein Seitenzweig parallel zur aktiven Zeitlinie löst weiterhin keinen Alarm aus und steht als Hinweis in der Ausgabe.

Zum Testen: `odoo pgbackrest repo-verify --bench-config <datei> --stanza <bereich>` für einen Bereich mit zwei Zeitlinien laufen lassen. Schließt die neue Zeitlinie direkt an die alte an, steht `wal_gaps_after_backup` auf 0. Fehlen dazwischen Segmente, erscheint `ACHTUNG: … Luecke(n) im WAL`.
