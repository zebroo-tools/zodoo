Der `odoo_metrics_exporter` (`RUN_DASHBOARD=1`) meldet jetzt den Zustand des Mailempfangs: `odoo_fetchmail_enabled`, `odoo_fetchmail_last_run_timestamp_seconds` und `odoo_fetchmail_error_timestamp_seconds` je Posteingangsserver sowie `odoo_mail_message_last_timestamp_seconds` je Nachrichtentyp. Bisher fiel ein abgeschalteter Mailabruf erst auf, wenn jemand eine Mail vermisste.

Update: `odoo reload && odoo build odoo_metrics_exporter && odoo up -d odoo_metrics_exporter`. Odoo selbst wird nicht neu gestartet.

Zum Prüfen: in Prometheus `odoo_fetchmail_enabled` abfragen. Jeder bestätigte Posteingangsserver steht auf 1, `time() - odoo_fetchmail_last_run_timestamp_seconds` bleibt bei wenigen Minuten.
