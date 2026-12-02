`odoo snapshot` on zfs no longer fails with "No zfs pool found for
/var/lib/docker/volumes" when the project user cannot read `/var/lib/docker`
(mode 710 on a stock Docker install): the dataset lookup now runs as root.
