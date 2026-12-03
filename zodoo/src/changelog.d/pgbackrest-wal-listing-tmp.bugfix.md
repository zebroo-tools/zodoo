`odoo pgbackrest repo-verify` (Modus `incremental`) meldet keine doppelten WAL-Segmente mehr wegen liegen gebliebener Temp-Dateien.

Bricht ein Upload ab, bleibt im WAL-Archiv eine `….pgbackrest.tmp` neben der fertigen Datei liegen; auf einem Speicher mit Object Lock lässt sie sich nicht löschen. Die WAL-Auswertung hat sie als zweite Kopie des Segments gezählt, den Bereich dort aufgeteilt und den Lauf als fehlerhaft gemeldet, obwohl alle Sicherungen heil waren. Jetzt zählen wie bei pgBackRest selbst nur fertige WAL-Dateien.
