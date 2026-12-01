`odoo backup show-dumps --json` gibt die Sicherungen in `DUMPS_PATH` als JSON
aus: je Datei Name, absoluter Pfad, Größe in Bytes, Änderungszeit (ISO 8601)
und Alter in Sekunden, neueste zuerst. Ordner und Symlinks werden übersprungen. `-n` gilt
wie bei der Tabelle (`-n 0` = alle).
