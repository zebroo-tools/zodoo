zodoo läuft jetzt auch mit rootless Podman, vorerst experimentell. Die docker-CLI und `docker compose` sprechen dabei mit dem Podman-Socket des Benutzers. Einrichtung und ungeprüfte Teile stehen in `docs/070-settings-reference.md`, Abschnitt „Rootless Podman“.

Mit Standardwerten bleibt die erzeugte Compose-Datei gleich. Vier Änderungen wirken aber auch unter Docker:

- `DOCKER_BUILDKIT` aus der Umgebung wird beachtet. Bisher setzte zodoo den Wert immer auf 1. Wer `DOCKER_BUILDKIT=0` exportiert hat, baut ab jetzt wirklich ohne BuildKit, also mit `docker compose build` statt mit `docker buildx bake`.
- `DOCKER_SOCKET` und `DOCKER_DATA_ROOT` gelten auch für coding, console, cronjobshell, dashboard, robot und vscode, nicht mehr nur für cronjobs. Unter rootless Docker oder mit eigenen Pfaden nach dem Update einmal `odoo reload` und `odoo up -d` ausführen. Diese Dienste sprechen dann mit dem Daemon des Benutzers.
- zodoo erkennt auch Container mit `/run/.containerenv`, also Podman, Toolbox und Distrobox. Dort bricht `odoo reload` ab, wenn es eine außerhalb erzeugte docker-compose.yml mit Pfaden aus dem Container überschreiben würde. Bewusst übergehen: `ZODOO_ALLOW_CONTAINER_RECONFIG=1`.
- `odoo pgbackrest verify` prüft auch verschlüsselte Repositorys. Bisher fehlte den Prüfcontainern die Passphrase, und die Probe brach mit Fehler 37 ab.

Im rootless Betrieb, auch mit rootless Docker, startet console mit `depends_on` statt `links`. Podman lehnt Container-Links ab, und `odoo up` brach deshalb ab.
