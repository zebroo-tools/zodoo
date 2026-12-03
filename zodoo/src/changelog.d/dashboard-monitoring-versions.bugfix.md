Der Monitoring-Stack (`RUN_DASHBOARD=1`) läuft auf aktuellen Versionen. Die alten Images hatten zusammen 27 kritische und über 600 hohe Sicherheitslücken mit verfügbarem Fix; mit den neuen Versionen sind es keine kritischen mehr.

| Dienst | alt | neu |
| --- | --- | --- |
| Grafana | 11.4.0 | 13.3.2 |
| Prometheus | 2.54.1 | 3.16.0 |
| Loki | 3.3.2 | 3.7.11 |
| Alloy | 1.5.1 | 1.22.0 |
| node-exporter | 1.8.2 | 1.13.1 |
| postgres-exporter | 0.16.0 | 0.21.1 |
| nginx-exporter | 1.4.0 | 1.5.3 |
| cadvisor (`zodoo_cadvisor`) | 0.55.1 | 0.61.1 |
| odoo_metrics_exporter | python:3.12-slim | python:3.15-slim |

Gut zu wissen vor dem Update:

- **Grafana migriert seine Datenbank beim ersten Start** (Volume `dashboard_grafana_data`) und kann danach nicht mehr mit 11.x starten. Dashboards und Datenquellen kommen aus der Provisionierung und sind nicht betroffen. Wer zurück will, sichert das Volume vorher.
- **Prometheus 3 liest die vorhandenen Messdaten weiter.** Ein Rückweg geht nur noch auf 2.55 oder neuer, nicht auf 2.54.
- **cadvisor kommt jetzt von `ghcr.io/google/cadvisor`** (auf gcr.io gibt es keine neueren Versionen) und braucht Docker Engine 25 oder neuer. zodoo legt `zodoo_cadvisor` beim nächsten `odoo up -d` selbst neu an.
- postgres-exporter bekommt die eigenen Abfragen jetzt per `--extend.query-path` statt über die Umgebungsvariable `PG_EXPORTER_EXTEND_QUERY_PATH` (die fällt mit 0.22 weg). Die seit 0.20 eigenständigen Kollektoren (settings, stat_activity, …) bleiben aus, es kommen also keine neuen Metriken dazu.
- Odoo selbst wird dabei nicht neu gestartet, nur die Monitoring-Container.

Update: `odoo reload && odoo build odoo_metrics_exporter && odoo up -d`.

Zum Prüfen: unter /system öffnet das Übersichts-Dashboard wie gewohnt, alle Panels zeigen Werte, auch die Kurven von vor dem Update. In Prometheus (`up`) sind alle Ziele `1`. `docker ps` zeigt `zodoo_cadvisor` mit dem Image von ghcr.io.
