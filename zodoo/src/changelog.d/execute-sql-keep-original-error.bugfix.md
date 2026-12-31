Bricht postgres die Verbindung mitten in einer SQL-Abfrage ab (etwa beim
Neustart während `db reset`), meldet zodoo jetzt den eigentlichen Fehler.

Bisher endete der Abbruch mit `psycopg2.InterfaceError: connection already
closed`. Diese Meldung kam vom Rollback auf der schon geschlossenen Verbindung
und hat den Fehler verdeckt, der den Abbruch erklärt. Bei einer
Hosting-Einrichtung stand deshalb im Log nur der Folgefehler aus
`aggressive_drop_db` → `_exists_db`.
