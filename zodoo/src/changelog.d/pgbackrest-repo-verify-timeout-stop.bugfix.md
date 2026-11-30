`odoo pgbackrest repo-verify` now stops the pgBackRest container when
`repo_verify_timeout` runs out (`docker stop`, then `docker kill`). Before,
only the `docker` client was killed and the container went on reading, with
its memory, long after the area had been marked as failed. The containers now
have fixed names (`repo-verify-<area>-<run id>-<n>`), the timeout reads
"Zeitlimit … erreicht, verify abgebrochen, Pruefcontainer gestoppt", and a
container that cannot be stopped shows up as `cleanup_error` in the proof file.
