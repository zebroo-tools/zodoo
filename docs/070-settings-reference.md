# Settings Reference

Settings are stored in plain `KEY=VALUE` text files. They are merged in this order (later overrides earlier):

1. `~/.odoo/images/**/default.settings` (zodoo defaults, don't edit)
2. `<project>/settings`
3. `/etc/odoo/settings` (system-wide)
4. `/etc/odoo/<projectname>/settings`
5. `<project>/.odoo/settings` (project-specific, can be committed to your repo)
6. `~/.odoo/settings` (user-wide)
7. `<project>/.odoo/run/settings`
8. `~/.odoo/settings.<projectname>` (written by `odoo setting KEY=VALUE`)

Environment variables do not override these files. They are only read inside
a container that has no settings file (e.g. k8s deployments).

Set settings via CLI:

```bash
odoo setting <KEY>=<VALUE>          # project-level (~/.odoo/settings.<projectname>)
odoo setting -u <KEY>=<VALUE>       # user-level (~/.odoo/settings)
odoo setting -s <KEY>=<VALUE>       # system-level (/etc/odoo/settings)
odoo setting <KEY>                  # read only
```

The `=` is required. `odoo setting <KEY> <VALUE>` (without `=`) writes nothing
and stops with an error that shows the corrected command
`odoo setting <KEY>=<VALUE>`.

The project settings hang on the project name, so renaming the folder loses
them, and two checkouts with the same folder name share them.

Or edit the files directly. Run `odoo reload` after manual edits.

---

## Project Settings

| Setting           | Default            | Description                                                                                                   |
| ----------------- | ------------------ | ------------------------------------------------------------------------------------------------------------- |
| `PROJECT_NAME`    | —                  | Container name prefix and postgres volume name. **Keep short** (max ~20 chars).                               |
| `DBNAME`          | PROJECT_NAME       | PostgreSQL database name.                                                                                     |
| `PROXY_PORT`      | —                  | HTTP port to access Odoo in browser. Set with `odoo setup next-port`.                                         |
| `DEBUG_PORT`      | —                  | Port for Python debugger. Set with `odoo setup next-port`.                                                    |
| `EXTERNAL_DOMAIN` | `http://localhost` | Public URL of the system. Comma-separated list of URLs is allowed; `odoo status` prints each on its own line. |

## Developer Settings

| Setting                  | Default | Description                                                                                                                                                                                                                                                                                               |
| ------------------------ | ------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `DEVMODE`                | `0`     | `1` = on restore: neutralize the database with Odoo's `odoo-bin neutralize` plus zodoo's additions (see [`odoo restore odoo-db`](./060-command-reference.md#odoo-restore-odoo-db-path)), reset all passwords to `DEFAULT_DEV_PASSWORD`. Project-specific scripts come from the MANIFEST key `neutralize`. |
| `DEFAULT_DEV_PASSWORD`   | `admin` | Password set for all users when `DEVMODE=1` and a DB is restored.                                                                                                                                                                                                                                         |
| `ODOO_DEMO`              | `0`     | `1` = load demo data on `db reset`.                                                                                                                                                                                                                                                                       |
| `ODOO_ENABLE_DB_MANAGER` | `0`     | `1` = enable Odoo's built-in database manager at `/web/database/manager`.                                                                                                                                                                                                                                 |

## Odoo Server

| Setting                  | Default       | Description                                                                                                                                                                                                                        |
| ------------------------ | ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ODOO_LOG_LEVEL`         | empty         | Odoo log level: `debug`, `info`, `warn`, `error`, `critical`. Empty: `warn` on real instances, `info` with `DEVMODE=1`. `warning` is accepted and written as `warn`.                                                               |
| `ODOO_DEBUG_LOGLEVEL`    | `info`        | Log level inside the debug container.                                                                                                                                                                                              |
| `ODOO_MAX_CRON_THREADS`  | `2`           | Cron threads of the cronjobs role. Web server, queue jobs, update and debug keep the value from their own config file.                                                                                                             |
| `ODOO_WORKERS_WEB`       | `6`           | Number of Odoo web worker processes.                                                                                                                                                                                               |
| `ODOO_PYTHON_VERSION`    | —             | Python version for the Odoo container (e.g. `3.13.13`). Empty: default of the Odoo version. Must be in the range of the Odoo source, see [Python inside the Odoo container](030-installation.md#python-inside-the-odoo-container). |
| `ODOO_KEEP_LOCALES`      | `en_US de_DE` | Locales in the image (e.g. `de_DE fr_FR`); missing ones are generated, others deleted. `en_US` always stays; unknown names fail the build.                                                                                         |
| `ODOO_INSTALL_LIBPOSTAL` | `0`           | **No effect.** Nothing reads it any more (checked 2026-09-06); libpostal was removed from the Odoo images. It is still written from `settings.txt` into every project.                                                             |

**Odoo 19 and later:** Odoo reads every config-file option also from an
environment variable `ODOO_<OPTION>`, and the environment beats the config
file. Some zodoo settings carry such names (`ODOO_MAX_CRON_THREADS`,
`ODOO_LOG_LEVEL`, `ODOO_DATA_DIR`, `ODOO_DBFILTER`). zodoo therefore does not
pass a variable to odoo-bin when the option is set in the role's config file;
the config file wins, as before Odoo 19. The Odoo log names the variables it
held back (`Not passing to odoo-bin (set in config_webserver): ...; effective max_cron_threads=0`). Options that are not in the config file still
come through the environment - e.g. `ODOO_LOG_LEVEL` keeps setting the log
level via the command line of the running roles.

## Containers

| Setting               | Default | Description                                                                                                                                                  |
| --------------------- | ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `RUN_ODOO`            | `1`     | Run the Odoo container (web + supervised sibling roles).                                                                                                     |
| `RUN_ODOO_CRONJOBS`   | `1`     | Spawn the cronjobs sibling role inside the odoo container. `0` = no cronjobs at all; the other roles run with `max_cron_threads = 0` from their config file. |
| `RUN_PROXY`           | `1`     | Run the Node.js reverse proxy.                                                                                                                               |
| `RUN_PROXY_PUBLISHED` | `0`     | `1` = expose proxy port to host (required for browser access).                                                                                               |
| `RESTART_CONTAINERS`  | `0`     | `1` = set `restart: unless-stopped` on all containers.                                                                                                       |

## PostgreSQL

| Setting                      | Default   | Description                                               |
| ---------------------------- | --------- | --------------------------------------------------------- |
| `POSTGRES_VERSION`           | `17`      | PostgreSQL major version, see below.                      |
| `HOST_DB_PORT`               | —         | Expose postgres on this host port (macOS/WSL only).       |
| `NAMED_ODOO_POSTGRES_VOLUME` | —         | Use a named external volume (not deleted with `down -v`). |
| `DB_SSLMODE`                 | `disable` | PostgreSQL SSL mode.                                      |

Supported values for `POSTGRES_VERSION`: `11`, `12`, `13`, `14`, `16`, `17`
(default) and `19`. The value selects the server image (`postgres/Dockerfile.<n>`)
and the client in every image that ships `psql`/`pg_dump` (pgbackrest,
pgtools, cronjobs). Servers 11 to 14 get client 14, newer servers their own
client. Any other value stops `odoo build` with an error.

Changing the version of an existing database:

- Only by dump and restore: `odoo backup odoo-db`, set the new version,
  `odoo reload`, `odoo build`, `odoo -f down --postgres-volume` (removes the
  database volume), `odoo up -d`, `odoo restore odoo-db`. A data directory of
  one major version does not start with another.
- pgBackRest backups (physical) restore only into the same major version.
  Take a new full backup after the switch.

## Python packages of installed modules

| Setting                     | Default | Description                                                                                                                                                                                                                 |
| --------------------------- | ------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `PYTHON_DEPS_FROM_DB`       | `1`     | `1` = `odoo reload` reads the installed modules from the database and adds their Python packages to the image, also for modules that are not on the MANIFEST install list. `0` = MANIFEST install list only.                |
| `PYTHON_DEPS_DBS`           | empty   | Comma-separated databases to read. Empty = `DBNAME`. Several databases give the union of their modules.                                                                                                                     |
| `PYTHON_DEPS_EXTRA_MODULES` | empty   | Comma-separated modules that are about to be installed and are not in the database yet. Pass them for one reload: `odoo reload -cR "PYTHON_DEPS_EXTRA_MODULES=mod_a,mod_b"`. A module without source code stops the reload. |

Details and rules: [MANIFEST → Python packages in the image](./080-manifest.md#python-packages-in-the-image).

## Queue Jobs

| Setting                                    | Default  | Description                                       |
| ------------------------------------------ | -------- | ------------------------------------------------- |
| `ODOO_QUEUEJOBS_CHANNELS`                  | `root:1` | Queue channel configuration: `root:4,magento2:1`. |
| `QUEUEJOBS_MAX_AGE_BEFORE_RESTART_MINUTES` | `120`    | Restart queuejob worker if idle for this long.    |

## Standard Odoo Image

| Setting                    | Default | Description                                                                         |
| -------------------------- | ------- | ----------------------------------------------------------------------------------- |
| `ODOO_STANDARD_IMAGE`      | `0`     | `1` = run the official `odoo:<version>` image from Docker Hub instead of our build. |
| `ODOO_STANDARD_IMAGE_NAME` | —       | Override the image reference (default `odoo:${ODOO_VERSION_INT}`).                  |

Everything around Odoo keeps working: proxy, postgres, pgbackrest and the whole
monitoring stack are independent of the Odoo image. What lives _inside_ our
image is gone, so these commands are unavailable or behave differently:

- `odoo shell` / `odoo debug odoo_debug` / unit tests / `odoo lang` — refused
  with a clear message (they need `/odoolib`).
- `odoo update` and `odoo db reset` run through the official Odoo CLI
  (`odoo -i <mods> -u <mods> --stop-after-init`) in a one-off container.
- `odoo backup files` does not see the filestore: it lives in the named
  volume `odoo-standard-data`, not under `${ODOO_FILES}`. The database is
  fully covered by pgbackrest.

## Rootless Docker

| Setting           | Default     | Description                                                                                                         |
| ----------------- | ----------- | ------------------------------------------------------------------------------------------------------------------- |
| `DOCKER_ROOTLESS` | auto-detect | `1` = the daemon behind `DOCKER_HOST` runs rootless. Unset: `odoo reload` asks `docker info` and writes the answer. |

Under rootless docker, root inside a container is the unprivileged host user;
every other container uid is a subuid nobody on the host owns. zodoo therefore
runs Odoo as root in the container: `OWNER_UID=0` and `ODOO_SUDO_CMD=0` are
forced, the entrypoint renames nothing. On the host, files keep belonging to
the user who runs the CLI.

The cronjobs container drives pgBackRest, offsite and the restart watchdog
through the docker socket. It gets `DOCKER_SOCKET` and `DOCKER_DATA_ROOT`, and
so do coding, console, cronjobshell, dashboard, robot and vscode
(defaults `/var/run/docker.sock`, `/var/lib/docker`); under rootless docker
`odoo reload` replaces the defaults with the user's own daemon (`DOCKER_HOST`
or `$XDG_RUNTIME_DIR/docker.sock`, and `docker info` → `DockerRootDir`).
Values set by hand are kept.

Use case: several instances on one machine, each under its own unix user with
its own rootless daemon - one instance's container cannot see another's files.
Odoo logs a warning about running as root; that is expected here.

## Rootless Podman (experimental)

The docker CLI and `docker compose` can talk to a rootless Podman service
instead of a docker daemon. This was tried on Ubuntu 24.04 with Podman 4.9.
Treat it as experimental and read the list of untested parts below first.

zodoo handles Podman like [rootless docker](#rootless-docker): `odoo reload`
detects it and takes the socket from `DOCKER_HOST`. In the shell profile of the
user who runs the instance:

```bash
export DOCKER_HOST=unix://$XDG_RUNTIME_DIR/podman/podman.sock
export DOCKER_API_VERSION=1.41
export DOCKER_BUILDKIT=0
export COMPOSE_BAKE=false
```

| Variable             | Value                        | Why                                                                                                                                 |
| -------------------- | ---------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| `DOCKER_HOST`        | the user's own Podman socket | Otherwise the CLI looks for the docker daemon.                                                                                      |
| `DOCKER_API_VERSION` | `1.41`                       | The API version Podman 4.9 speaks.                                                                                                  |
| `DOCKER_BUILDKIT`    | `0`                          | Podman has no BuildKit. zodoo's default is `1`. With `0`, `odoo build` runs `docker compose build` instead of `docker buildx bake`. |
| `COMPOSE_BAKE`       | `false`                      | Bake needs BuildKit too.                                                                                                            |

These four are environment variables, so `odoo setting` does not set them. Cron
jobs and systemd units on the host need them as well.

`PROXY_DNS_SERVER` is a zodoo setting. Podman's DNS server listens on the
gateway address of the project network, not on docker's `127.0.0.11`. Without
the setting the proxy cannot resolve `odoo` and answers with 503. The network
exists after the first `odoo up -d`:

```bash
docker network ls
docker network inspect <network> --format '{{(index .IPAM.Config 0).Gateway}}'
odoo setting PROXY_DNS_SERVER=<gateway address>
odoo reload
odoo up -d
```

Check the address again if the network was recreated.

### Server setup

Give every instance its own unix user with

- a home directory with mode `700`,
- its own range in `/etc/subuid` and `/etc/subgid`,
- lingering (`loginctl enable-linger <user>`), so containers run without a login,
- its own Podman socket (`systemctl --user enable --now podman.socket`).

**Restart after a reboot.** zodoo uses `restart: unless-stopped`, but the
`podman-restart.service` of Podman 4.9 only starts containers with `always`.
Enable the unit for the user (`systemctl --user enable podman-restart.service`)
and add a drop-in, e.g.
`/etc/systemd/user/podman-restart.service.d/unless-stopped.conf`. The empty
`ExecStop=` drops the original stop command. That one fails when no container
has the policy `always`, and systemd would then skip the next one:

```ini
[Service]
ExecStart=/usr/bin/podman $LOGGING start --all --filter restart-policy=unless-stopped
ExecStop=
ExecStop=/usr/bin/podman $LOGGING stop --filter restart-policy=always --filter restart-policy=unless-stopped
```

Unlike docker, this also starts containers you stopped on purpose, e.g. with
`odoo stop`: the filter only looks at the policy, not at why a container is
down. To keep a service off across reboots, disable it with its `RUN_...`
setting or remove its container.

**Hide the processes of other users.** Mount `/proc` with `hidepid` in
`/etc/fstab`. Keep `nosuid,nodev,noexec`; `defaults` alone would drop them:

```
proc /proc proc nosuid,nodev,noexec,relatime,hidepid=invisible 0 0
```

This is not enough on its own, because systemd tells every user the command
lines of all units over D-Bus. Deny those calls to everyone but root, e.g. in
`/etc/dbus-1/system.d/zz-no-foreign-processes.conf`:

```xml
<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-BUS Bus Configuration 1.0//EN" "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <policy context="default">
    <deny send_destination="org.freedesktop.systemd1" send_interface="org.freedesktop.systemd1.Manager" send_member="GetUnitProcesses"/>
    <deny send_destination="org.freedesktop.systemd1" send_interface="org.freedesktop.systemd1.Service" send_member="GetProcesses"/>
    <deny send_destination="org.freedesktop.systemd1" send_interface="org.freedesktop.systemd1.Slice" send_member="GetProcesses"/>
    <deny send_destination="org.freedesktop.systemd1" send_interface="org.freedesktop.systemd1.Scope" send_member="GetProcesses"/>
    <deny send_destination="org.freedesktop.systemd1" send_interface="org.freedesktop.systemd1.Socket" send_member="GetProcesses"/>
    <deny send_destination="org.freedesktop.systemd1" send_interface="org.freedesktop.systemd1.Mount" send_member="GetProcesses"/>
    <deny send_destination="org.freedesktop.systemd1" send_interface="org.freedesktop.systemd1.Swap" send_member="GetProcesses"/>
  </policy>
  <policy user="root">
    <allow send_destination="org.freedesktop.systemd1"/>
  </policy>
</busconfig>
```

The rule covers the process lists only. Any user can still read the properties
of a system unit, e.g. `systemctl show <unit> -p ExecStart`. Keep secrets out of
the arguments of system units.

### Not tested under Podman

- the monitoring stack (dashboard, host cAdvisor, logsio),
- the web router,
- database snapshots,
- offsite backup,
- coding, console, cronjobshell, robot, vscode and novnc,
- docker and Podman side by side on one machine,
- continuous operation under load,
- other distributions and Podman versions.

Memory limits take effect. CPU limits are set on the container, but whether they
hold was not measured.

## Registry

| Setting                              | Default | Description                                                                        |
| ------------------------------------ | ------- | ---------------------------------------------------------------------------------- |
| `HUB_URL`                            | —       | Docker registry: `host:port/path` or `user:password@host:port/path`.               |
| `REGISTRY`                           | `0`     | `1` = rewrite all image URLs to HUB_URL, disable local builds. Use on production.  |
| `DOCKER_IMAGE_TAG`                   | —       | Tag for registry images (e.g. `latest`, `v1.2.3`).                                 |
| `ZODOO_JOBQUEUE_MAX_ATTEMPTS`        | `3`     | Attempts per background upload job in total; `0` = never retry a failed job.       |
| `ZODOO_JOBQUEUE_RETRY_DELAY_MINUTES` | `10`    | Minimum wait after a failed attempt before the next `odoo run-crontab` retries it. |
| `ZODOO_JOBQUEUE_RETRY_MAX_AGE_HOURS` | `24`    | Failed jobs older than this are not retried any more.                              |

## Memory Limits

| Setting                       | Default | Description                               |
| ----------------------------- | ------- | ----------------------------------------- |
| `LIMIT_MEMORY_HARD_WEB`       | `18 GB` | Hard memory limit for web worker (bytes). |
| `LIMIT_MEMORY_SOFT_WEB`       | `16 GB` | Soft memory limit for web worker.         |
| `LIMIT_MEMORY_HARD_QUEUEJOBS` | `18 GB` | Hard memory limit for queuejob worker.    |
| `LIMIT_MEMORY_HARD_CRON`      | `18 GB` | Hard memory limit for cron worker.        |
| `LIMIT_MEMORY_HARD_UPDATE`    | `88 GB` | Memory limit during module updates.       |

Those are Odoo's own limits and are only enforced in prefork mode, where
the master watches its workers. The cron and queuejob roles run with
`workers = 0`, so nothing enforces them there. The settings below are
Docker limits on the container itself and work regardless — when the
limit is hit, that container is killed and restarted instead of the
kernel OOM killer picking a victim on the whole host.

| Setting                    | Default | Description                                                   |
| -------------------------- | ------- | ------------------------------------------------------------- |
| `MEM_LIMIT_ODOO`           | —       | Container memory limit for the odoo container(s), e.g. `16g`. |
| `MEM_LIMIT_ODOO_WEB`       | —       | Overrides `MEM_LIMIT_ODOO` for the web role.                  |
| `MEM_LIMIT_ODOO_CRON`      | —       | Overrides `MEM_LIMIT_ODOO` for the cron role (v11/v13).       |
| `MEM_LIMIT_ODOO_QUEUEJOBS` | —       | Overrides `MEM_LIMIT_ODOO` for the queuejob role (v11/v13).   |

Unset = unlimited (the default). `odoo_update` and `odoo_debug` are never
limited — updates and migrations are expected to be memory hungry.

## APT Proxy (build acceleration)

| Setting          | Description                                                                 |
| ---------------- | --------------------------------------------------------------------------- |
| `APT_PROXY_IP`   | IP of apt-cacher-ng proxy, speeds up Docker builds by caching apt packages. |
| `RUN_APT_CACHER` | `1` = run the built-in apt-cacher container.                                |

## Warmup (startup performance)

| Setting                | Default          | Description                                   |
| ---------------------- | ---------------- | --------------------------------------------- |
| `MAX_WARMUP_WORKERS`   | ODOO_WORKERS_WEB | Override warmup worker count.                 |
| `MAX_PARALLEL_WARMUP`  | `4`              | Max concurrent warmup HTTP requests.          |
| `ODOO_READY_TIMEOUT_S` | `60`             | Seconds to wait for Odoo to become reachable. |
| `ODOO_WARMUP_REQUESTS` | worker count     | Total warmup requests to send.                |

## Web handover (`odoo handover`)

| Setting                         | Default | Description                                                             |
| ------------------------------- | ------- | ----------------------------------------------------------------------- |
| `ODOO_HANDOVER_PORT_OFFSET`     | `100`   | Port offset of the second web process (http and gevent port).           |
| `ODOO_HANDOVER_READY_TIMEOUT_S` | `300`   | Seconds the second web process may take until `/web/login` answers.     |
| `ODOO_HANDOVER_SWITCH_WAIT_S`   | `3`     | Seconds after the switch before draining (the proxy re-reads each 1 s). |
| `ODOO_HANDOVER_DRAIN_TIMEOUT_S` | `120`   | Seconds the old process may finish open requests before it is stopped.  |

## Extra Odoo config

Append arbitrary Odoo server config via settings:

```bash
# Add to [options] section of odoo.conf:
EXTRA_CONFIG_my_key=value

# Or edit ~/.odoo/settings/odoo.config (or odoo.config.<PROJECT_NAME>):
```

```ini
[options]
setting1=value1

[queue_job]
channels=root:4
```

## Encrypted Offsite Backup (restic)

Full guide: [11-offsite-backup.md](150-offsite-backup.md). Against our own
backup server, do not set these by hand — `odoo offsite register` fills them in.

| Setting                       | Default                     | Description                                                                                                                                                                                                                                              |
| ----------------------------- | --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `RUN_OFFSITE`                 | `0`                         | Enables the offsite service. On DEVMODE machines it stays off unless `OFFSITE_FORCE_IN_DEVMODE=1`.                                                                                                                                                       |
| `OFFSITE_REPO`                | _(empty)_                   | Target: `rest:https://host:8000/<area>/` (our backup server), `sftp:user@host:port/path`, or a path on a mounted filesystem. Empty means "not configured" — the backup command then explains itself instead of doing nothing.                            |
| `OFFSITE_REST_USER`           | _(empty)_                   | Area account on the backup server (`rest:` targets). Governs who may **write**, not who may read.                                                                                                                                                        |
| `OFFSITE_REST_PASSWORD`       | _(empty)_                   | Password for that account.                                                                                                                                                                                                                               |
| `OFFSITE_PASSPHRASE`          | _(empty)_                   | Repository key. **Without it the backups are lost** — it must exist outside this machine (1Password / the hosting backend).                                                                                                                              |
| `OFFSITE_ENROLL_URL`          | `https://10.222.0.106:8443` | Enrollment service that `odoo offsite register` talks to.                                                                                                                                                                                                |
| `OFFSITE_LOCAL_DIR`           | _(empty)_                   | Host directory mounted into the container — only for path targets, so `OFFSITE_REPO` reads the same on both sides.                                                                                                                                       |
| `OFFSITE_BACKUP_CRON`         | `0 4 * * *`                 | Nightly run, deliberately after the pgBackRest backup (02:00).                                                                                                                                                                                           |
| `OFFSITE_KEEP_DAILY`          | `7`                         | Retention. Against append-only targets these describe what should apply **server-side**; the client cannot prune there.                                                                                                                                  |
| `OFFSITE_KEEP_WEEKLY`         | `4`                         |                                                                                                                                                                                                                                                          |
| `OFFSITE_KEEP_MONTHLY`        | `6`                         |                                                                                                                                                                                                                                                          |
| `OFFSITE_COMPRESSION`         | `auto`                      | `auto`, `off` (already-compressed sources) or `max` (line costs more than CPU).                                                                                                                                                                          |
| `OFFSITE_INCLUDE_DUMPS`       | `0`                         | Also back up all of `$DUMPS_PATH`. Off by default: with pgBackRest the database is already covered, and the dumps folder often holds many old states.                                                                                                    |
| `OFFSITE_ALLOW_WITHOUT_DB`    | `0`                         | Emergency exit for the completeness check. The run aborts when no database state would be in the snapshot — a snapshot of attachments alone looks like a backup until someone restores. Only set this when the database is provably backed up elsewhere. |
| `OFFSITE_ALLOW_WITHOUT_FILES` | `0`                         | The same check in the other direction: the run aborts when the filestore is missing or empty — which is exactly what an unmounted volume looks like. The database would be saved, the attachments not, and it would only show up on restore.             |
| `OFFSITE_LAYOUT`              | `split`                     | `split` writes two repositories per area, `<area>/db` and `<area>/files`, so each part has its own visible age on the backup server. `flat` is the old single-repository behaviour and exists for legacy installations only.                             |
| `OFFSITE_WO_URL`              | _(empty)_                   | Write-only receiver for the filestore. Set together with `OFFSITE_WO_RECIPIENT` it replaces the restic `files` stream: the machine can then neither read nor delete what it uploaded.                                                                    |
| `OFFSITE_WO_RECIPIENT`        | _(empty)_                   | age **public** key for the write-only path. The private key belongs in 1Password — without it the filestore cannot be restored, with it on the machine the point is lost.                                                                                |
| `OFFSITE_WO_DB_RECIPIENT`     | _(empty)_                   | age **public** key for the write-only database stream (base backups + WAL). Set together with `OFFSITE_WO_URL` it replaces the restic `db` stream. A different key from the filestore one on purpose.                                                    |
| `OFFSITE_WAL_CRON`            | `* * * * *`                 | How often WAL segments are pushed. Every minute, so a machine loss costs a minute of transactions rather than a night. Quiet no-op when there is nothing new.                                                                                            |
| `OFFSITE_UPLOAD_LIMIT`        | `0`                         | Upload brake in KiB/s, `0` = unlimited.                                                                                                                                                                                                                  |
| `OFFSITE_FORCE_IN_DEVMODE`    | `0`                         | Run offsite backups on a DEVMODE machine anyway (testing).                                                                                                                                                                                               |

## Update strategy

| Setting           | Value     | Description                                                     |
| ----------------- | --------- | --------------------------------------------------------------- |
| `UPDATE_STRATEGY` | _(empty)_ | Update all modules listed in MANIFEST `install`.                |
| `UPDATE_STRATEGY` | `odoo.sh` | Only update modules changed since last deployment (by version). |
