`odoo snapshot save` on zfs no longer stops postgres: it runs a `CHECKPOINT`
and then one atomic `zfs snapshot` over the postgres dataset and the
filestore dataset of the database (the filestore directory becomes a dataset
on the first save; a filestore in the shared `_common` pool is left out with
a hint). `--stop` keeps the previous behaviour. `odoo snapshot restore`
stops postgres immediately, swaps the datasets for clones of the snapshot and
starts again; with pgBackRest it promotes to a new timeline and runs
`pgbackrest check`, so archiving keeps working.
