Builds no longer fail when the apt cache is down or cannot start (for
example after the cache container exited, or on a rootless docker host
where `APT_PROXY_IP` cannot be bound). apt in the build checks on every run
whether the cache answers and otherwise downloads directly; the build only
gets slower. This also covers image builds that `docker compose` starts on
its own, e.g. during a restore. The apt and pypi cache containers now run
with restart policy `unless-stopped`; existing containers are switched over
on the next `odoo build`. Existing projects pick this up with `odoo reload`.
