`odoo offsite ...` bricht mit einer klaren Meldung ab, wenn das Offsite-Image auf dem Host fehlt. Bisher versuchte der nächtliche Lauf, es im Cronjob-Container selbst zu bauen, und scheiterte dort mit einem irreführenden Build-Fehler.

`odoo build <Maschine>` und `odoo update` bauen das fehlende Image bei `RUN_OFFSITE=1` mit. Schlägt dieser Bau beim Update fehl, bleibt das Update gültig und die Meldung erscheint in Rot.
