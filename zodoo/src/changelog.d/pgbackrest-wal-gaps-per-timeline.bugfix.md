`odoo pgbackrest repo-verify` zählt WAL-Lücken jetzt je Zeitlinie. Bisher galt ein Seitenzweig als Lücke, etwa von einer zurückgespielten Kopie, die ein paar Segmente ins selbe Repository geschrieben hat. Der Alarm blieb dann stehen, obwohl auf der aktiven Zeitlinie nichts fehlte.

`wal_gaps_after_backup` zählt nur noch Lücken auf Zeitlinien mit eigener Sicherung, und zwar ab deren ältester Sicherung. Zeitlinien mit WAL, aber ohne Sicherung stehen im neuen Feld `wal_timeline_switches` und in der Ausgabe als `HINWEIS: Zeitlinie …`. Solange es nach einem Wechsel auf der neuen Zeitlinie noch keine Sicherung gibt, zählt eine Lücke dort nur in `wal_gaps`.

Zum Testen: `odoo pgbackrest repo-verify --bench-config <datei> --stanza <bereich>` für einen Bereich mit Seitenzweig laufen lassen. Die Ausgabe nennt die Zeitlinie als Hinweis, `wal_gaps_after_backup` steht auf 0. Fehlt auf der Zeitlinie der Sicherungen ein Segment, erscheint weiterhin `ACHTUNG: … Luecke(n) im WAL`.
