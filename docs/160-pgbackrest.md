# Database backup and point-in-time recovery (pgBackRest)

`RUN_PGBACKREST=1` gives the instance continuous WAL archiving plus scheduled
base backups, and with them recovery to **any second** inside the retention
window rather than to last night's dump.

This replaces the earlier barman integration. The two solve the same problem and
differ in one structural way that explains everything else on this page:

|                                    | barman (removed)                                          | pgBackRest                                       |
| ---------------------------------- | --------------------------------------------------------- | ------------------------------------------------ |
| WAL capture                        | **streamed** (`pg_receivewal` against a replication slot) | **archived** (`archive_command`)                 |
| Runs inside the postgres container | nothing                                                   | the `archive_command`, so the binary lives there |
| Incremental granularity            | whole files (rsync hardlinks)                             | **8 KiB pages** (block incremental)              |
| Expiry                             | `retention_policy`, applied by barman's cron              | part of every backup run                         |

The page-level incrementals are the reason for the switch: postgres already
knows which pages changed, so nothing has to be rediscovered by hashing a byte
stream.

## Setting a machine up against the backup server

The whole path, in order, from a fresh checkout to a verified backup. Nothing
here is optional and nothing is out of order - the enrolment deliberately needs
two calls with a human in between.

### Before you start

Nothing, in the normal case. Both addresses are reachable from the internet:

| Address                         | Purpose                                                 |
| ------------------------------- | ------------------------------------------------------- |
| `enroll.backup.zebroo.de` (443) | the enrolment service - ordinary HTTPS behind the proxy |
| `db.backup.zebroo.de` (443)     | the repository - pgBackRest's own protocol, own address |

They are reached differently on purpose. The enrolment service speaks HTTP, so
it sits behind the same proxy as every other site and carries a publicly issued
certificate. The repository cannot: pgBackRest speaks its own protocol and
authorises by client certificate, which a terminating proxy would throw away.
It therefore has its **own public address** rather than living as a vhost, and
answers on 443 because only 80, 443 and 1194 reach us from the internet.

A machine therefore needs no VPN membership to be backed up. That matters
beyond convenience: the backup traffic does not pass through the VPN
concentrator, which is the wrong path for bulk data.

### 1. Check out and build

```
git clone <project> && cd <project>
odoo reload
odoo build
```

`odoo build` matters more here than usual: pgBackRest refuses to talk to a
different version of itself, so the sidecar and all postgres images are pinned
to `PGBR_VERSION` at build time. An image built months ago against a different
version will fail later with a `ProtocolError` - and it will fail at 2 a.m.
against the backup server, not now.

### 2. Ask for a stanza

```
odoo pgbackrest register
```

This files a request and stops. Nothing exists on the backup server yet - no
certificate, no passphrase. The command prints the request number and what
happens next.

### 3. Someone approves it

Three ways, same effect - they run the same code on the backup server:

- **In the mask.** An admin opens `https://enroll.backup.zebroo.de/`, checks
  the name against the customer, and approves.
- **On the backup server.** `pgbackrest-enroll list`, then
  `pgbackrest-enroll approve <id> --projekt <nr>`. For whoever has a shell
  there but no browser inside the VPN.
- **Right here.** `odoo pgbackrest register --approve` asks for the enrolment
  secret - only Zebroo has it - and approves this machine's own request on the
  spot. It needs the pickup token that was written when the request was filed,
  so it can only ever approve _this_ request, not somebody else's.

Only in that moment do the client certificate and the passphrase come into
existence, and they are shown exactly once.

Then the envelope with the passphrase is filed at the project in
hosting.zebroo.de. **Until that has happened the machine gets nothing** - and
that condition is checked, not ticked: what releases the credentials is a
successful filing, on every one of the three ways above. A passphrase that
lives only on the machine being backed up is worthless in the one situation
backups exist for.

If the project cannot be determined (a machine hosting does not know, or
hosting is unreachable), the approval stays open. Somebody assigns it later
with `pgbackrest-enroll push <id> --projekt <nr>`; the request keeps its
values until then.

### 4. Collect the credentials

```
odoo pgbackrest register
```

The same command again. This time it writes:

- `ca.crt`, `client.crt` and `client.key` into `$HOST_RUN_DIR/pgbackrest/cert/`
  (the key at 0600, which pgBackRest insists on)
- `PGBR_STANZA`, `PGBR_REPO_HOST`, `PGBR_REPO_HOST_PORT`, `PGBR_CIPHER_TYPE`,
  `PGBR_CIPHER_PASS`, `PGBR_BACKUP_FROM` and `RUN_PGBACKREST` into the settings
- the filestore stream as well, if the server issued one

Handed out **exactly once**. A second call answers `delivered` and nothing
else; from then on the copy that exists is the one in 1Password and at the
project.

### 5. Bring it up and check

```
odoo reload && odoo up -d
odoo pgbackrest check
```

`check` is not a formality. It verifies that both ends run the same version,
that the certificate is accepted for this stanza, and that a WAL segment
actually arrives on the far side. If it passes, the path works end to end.

### 6. First backup

```
odoo pgbackrest backup --type full
odoo pgbackrest info
```

`info` should show the full backup with a repository size well below the
database size. From here the cron entries take over: full on Sundays,
differential the rest of the week (`PGBR_FULL_CRON`, `PGBR_DIFF_CRON`).

### What you do not have to do

- **Set retention.** `register` leaves the documented default in place
  (14 days, time-based). Where it is _enforced_ depends on who holds the
  passphrase - see below.
- **Set `RUN_PGBACKREST`.** `register` does it.
- **Create the stanza.** The sidecar does it on startup.

### Several projects on one machine

Each project gets its own volume (`<project>_pgbackrest_data`) and its own
stanza (the project name), so they never mix - not locally, and not in a shared
repository on the backup server, where `tls-server-auth` binds each certificate
to exactly its stanza.

What is _not_ separated automatically is the load. All projects inherit the
same cron times, so ten projects start ten backups at 02:00, each with
`PGBR_PROCESS_MAX` processes. On a dense machine, stagger them and lower the
parallelism:

```
odoo setting PGBR_FULL_CRON="30 2 * * 0"
odoo setting PGBR_PROCESS_MAX=2
```

## What runs where

```
┌──────────────────────┐        ┌──────────────────────────┐
│ postgres container   │        │ pgbackrest sidecar       │
│  archive_command ────┼───┐    │  reads PGDATA            │
│  pgbackrest (client) │   │    │  pg_backup_start/stop    │
└──────────┬───────────┘   │    └───────────┬──────────────┘
           │ shared volumes │                │
           ├── PGDATA ──────┴────────────────┤
           └── /var/run/postgresql (socket) ─┘
```

Two shared mounts, and neither is a convenience:

- **PGDATA**, because pgbackrest reads the data directory directly.
- **the socket directory**, because pgbackrest has _no option_ to reach postgres
  over TCP. `pg1-host` means "run the pgbackrest process on that remote
  machine", not "connect libpq there" — since it must read PGDATA anyway, it
  always considers itself co-located with the cluster. Inside a compose stack
  that co-location has to be manufactured, and these two volumes are how.

The `archive_command` is executed by the postgres server process itself, which
is why `pgbackrest` is installed in the postgres images too. Without
`RUN_PGBACKREST=1` nothing of it is configured and postgres keeps its stock
setup.

## Repository topology

Two modes, chosen by whether `PGBR_REPO_HOST` is set.

### Local repository (development, testing)

Empty `PGBR_REPO_HOST`. The repository lives in the `pgbackrest_data`
volume on this machine. No certificates, no second host — and the only mode that
works without a backup server. Backups are driven from here.

### Repository host (production)

`PGBR_REPO_HOST=<backup server>`, transport TLS. The repository lives on
the backup server. **Who drives the backup** is then a second decision,
`PGBR_BACKUP_FROM`, and it decides both the firewall shape and where
retention is configured.

|                                  | `here` (default)    | `repo-host`                                             |
| -------------------------------- | ------------------- | ------------------------------------------------------- |
| runs `backup` and `expire`       | this machine        | the backup server                                       |
| connections                      | **all outbound**    | outbound WAL **plus inbound** on `PGBR_TLS_SERVER_PORT` |
| open port on this machine        | none                | yes                                                     |
| can this machine delete backups? | **yes**             | no                                                      |
| retention configured             | **on this machine** | on the backup server                                    |

**`repo-host` is the stronger shape.** This machine holds no repository
passphrase, has no delete rights, and can only push WAL — stronger than an
append-only target, because it never touches the repository storage at all.

**`here` is the shape that survives a restrictive network**, and it is the
default because a misconfigured `repo-host` fails silently until backup time.

> **At Zebroo, `repo-host` is theory.** Our backup server is deliberately built
> so it cannot run in that mode: it carries no `pg1-host` for any stanza, and —
> more to the point — **no `repo1-cipher-pass`**. Pulling requires the repo host
> to decrypt, and refusing it that ability is the whole design. Both instances
> therefore run `BACKUP_FROM=here`. Read the `repo-host` column as _what
> pgbackrest and zodoo support_, not as an option that is one setting away.
> The delete rights it hands this machine are only acceptable if something
> downstream keeps a copy the machine cannot reach — see _Where the protection
> lives_ below.

Either way the certificate in `$HOST_RUN_DIR/pgbackrest/cert/` is an
**identity**, not a key: it proves who may write, and opens nothing.
`tls-server-auth` binds one client certificate to one stanza, so a certificate
signed by the same CA cannot back up somebody else's instance.

### Retention lives wherever the passphrase lives

`expire` has to **read** `backup.info`, and that file is encrypted by the
client. That single fact decides where retention can run at all — and it comes
out differently for the two `BACKUP_FROM` modes:

|                                       | `here` (pushed)  | `repo-host` (pulled) |
| ------------------------------------- | ---------------- | -------------------- |
| who holds the repository passphrase   | this machine     | the backup server    |
| who can therefore run `expire`        | **this machine** | the backup server    |
| where `repo1-retention-*` is rendered | **here**         | on the backup server |

With `BACKUP_FROM=here` the backup server is a TLS storage endpoint and
nothing more. It never sees the passphrase — that is the point of the shape —
so an `expire` started there dies with

    ERROR [029]: unable to load info file ... FormatError: ... Salted__

Retention therefore belongs in this machine's own configuration, and
pgBackRest appends an `expire` to every backup anyway; it simply needs a rule
to apply. `PGBR_RETENTION_*` is rendered here for exactly that reason.

**This was the other way round until 31.08.2026.** The rule then was _the
machine that manages the disk manages the retention_, which sounds right and
does not work: the backup server cannot read the file it would have to
evaluate. The consequence was that expire ran **nowhere** — configured on
neither side, a cleanup that existed on paper only, with the repository
growing until somebody noticed the disk.

**What this does not mean.** It is tempting to read the old arrangement as a
safety control — "the instance cannot delete its own history". It never was
one. An instance holds its passphrase and its own client certificate, so it
can run

```bash
pgbackrest --stanza=<stanza> expire
```

against the repository whether or not `repo1-retention-*` appears in its
configuration; tried on 06.09.2026, it completes. What actually protects the
history against a compromised instance is the **immutable second store**
(object lock), not a missing config line — see _Where the protection lives_.

`PGBR_RETENTION_*` applies to a local repository and to `BACKUP_FROM=here`.
Only with `BACKUP_FROM=repo-host`, where this machine holds no passphrase and
no delete rights, does retention move to the backup server.

### The value is the server's; this setting is a wish

Since 07.09.2026 the backup server **decides** the retention, even though the
instance **executes** it. `PGBR_RETENTION_FULL` is therefore a wish, and the
precedence when the configuration is rendered is:

|     |                                                        |
| --- | ------------------------------------------------------ |
| 1.  | `PGBR_RETENTION_FULL_EFFECTIVE` — what the server said |
| 2.  | `PGBR_RETENTION_FULL` — the wish                       |
| 3.  | the documented default (14 days)                       |

Deliberately in that order and **not** the larger of the two: otherwise a high
wish could outbid the policy and the server would be back to not deciding.

```bash
odoo pgbackrest policy      # fetch the policy in force and store it
odoo reload                 # it takes effect from here
```

`register` already brings the policy along, plus a token that authorises
asking again later — a change on the server reaches an existing instance no
other way. `CRONJOB_PGBACKREST_POLICY` re-asks weekly.

**The setting was deliberately not renamed.** A rename would have broken every
project that had set it, for an effect the server's answer overrides anyway.

**What the cron job does not do is make it effective.** The fetched value lands
in the settings and is rendered at the next `odoo reload`; a reload from inside
a container aborts on purpose (wrong bind-mount paths, see 11.0.1), so the job
cannot do it itself. Until then the old value applies — and that gap is what
`backup.retention.tooshort` on the backup server is for.

An area enrolled before 07.09.2026 has no token. `odoo pgbackrest policy` then
says so instead of failing quietly, and the cron entry is cleared rather than
failing weekly.

> **The one thing to actually check:** if the backup server has no scheduled
> `expire`, _nothing_ expires — the Odoo side no longer does it and the backup
> server was never asked to. The repository then grows until the disk is full.
> This is a real trade for having one source of truth, and it is the same
> failure mode that let a dump directory reach 3.4 TB.

### Where the protection lives

With `BACKUP_FROM=here` a compromised Odoo machine can delete from the
repository on the backup server. That is inherent to pushing: the machine that
writes can unwrite.

This is acceptable when the backup server copies the repository onward to a
target the Odoo machine cannot reach — a write-only or append-only destination.
The property has not disappeared, it has moved one layer out. Two consequences
are easy to miss:

- **The downstream target's retention is a third, independent policy.**
  pgBackRest does not know about it and cannot govern it. Whatever was already
  copied onward is outside the reach of any `expire`. If that target keeps
  longer than the backup server does, those extra backups are still there but
  the pgBackRest catalogue no longer references them — restoring from that far
  back means fetching a base backup plus its WAL range by hand.
- **The exposure window is the copy interval.** Anything deleted before the
  next onward copy runs was never protected. A copy that runs right after the
  nightly backup is a much smaller window than one that runs weekly.

### Ports, firewalls, and why this is not HTTPS

The repo-host topology needs **two connections in opposite directions**, which
is the part worth knowing before writing a firewall rule:

| direction                        | carries                                          | port setting           | when                         |
| -------------------------------- | ------------------------------------------------ | ---------------------- | ---------------------------- |
| this machine → backup server     | WAL, and with `BACKUP_FROM=here` the backups too | `PGBR_REPO_HOST_PORT`  | always                       |
| backup server → **this machine** | the base backup — the repo host pulls            | `PGBR_TLS_SERVER_PORT` | only `BACKUP_FROM=repo-host` |

The inbound one surprises people. It is not an accident: the repo host runs
`pgbackrest backup` precisely so that this machine never touches the
repository. `BACKUP_FROM=here` removes that direction entirely.

Both ports are freely settable, so **443 on either side is fine** and is the
usual answer to a firewall that only lets 443 out. What it does _not_ do is turn
this into HTTPS:

> pgBackRest speaks **its own protocol inside TLS**, not HTTP inside TLS, and it
> authenticates with **mutual TLS** — `tls-server-auth` maps a client
> certificate's CN to a stanza.

So:

- **Port-based firewall** — use 443, done.
- **L7 reverse proxy that terminates TLS** (nginx `http`, Traefik HTTP router,
  Cloudflare) — **does not work.** There are no HTTP requests to route, and
  terminating the TLS discards the client certificate the authorisation is
  built on.
- **TCP or SNI passthrough** (nginx `stream`, HAProxy `mode tcp`, Traefik TCP
  router with `passthrough`) — works, because the bytes are handed through
  untouched. This is the way to put it on 443 alongside real web traffic.

If an inbound port is not acceptable at all, `PGBR_BACKUP_FROM=here`
makes every connection outbound. See the table above for what that costs.

> **Not turnkey yet.** There is no enrolment command. The certificates
> (`ca.crt`, `server.crt`, `server.key`, `client.crt`, `client.key`) have to be
> placed in `$HOST_RUN_DIR/pgbackrest/cert/` by hand, and the backup server side
> — a repo host running `pgbackrest server` against the NFS mount — does not
> exist yet either. Until it does, leave `PGBR_REPO_HOST` empty.

## Schedule and retention

The defaults are a **weekly full plus daily differentials**, not a nightly full.
At roughly 16 GiB per full for a 45 GiB database, a nightly full is 5.8 TiB a
year for a single instance.

| Setting                  | Default       |                                                 |
| ------------------------ | ------------- | ----------------------------------------------- |
| `PGBR_FULL_CRON`         | `0 2 * * 0`   | Sunday — the quietest day, so the cheapest slot |
| `PGBR_DIFF_CRON`         | `0 2 * * 1-6` | daily                                           |
| `PGBR_INCR_CRON`         | _(empty)_     | opt-in, intra-day                               |
| `PGBR_RETENTION_FULL`    | `14`          | with `..._TYPE=time`: days of continuous PITR   |
| `PGBR_RETENTION_ARCHIVE` | _(empty)_     | empty = continuous WAL across the whole window  |

**Diff rather than incr for the daily rhythm** is deliberate: a differential
depends only on the full, an incremental on its predecessor. A chain of six
incrementals has to be read end to end on restore, and one damaged link takes
its successors with it. With block-level incrementals a diff costs barely more.

Intra-day incrementals do not improve the recovery _point_ — the WAL archive
already gives every second. They shorten the recovery _time_, because less WAL
has to be replayed, and replay is single-threaded.

### The WAL retention lever

`PGBR_RETENTION_ARCHIVE` empty keeps the WAL for every retained full
backup, i.e. a continuous window. Setting it to a number keeps continuous WAL
only for that many recent backups; older ones stay restorable, but only to their
own end point.

That is how to keep old states without paying for the gaps between them.

These apply to a local repository and to `BACKUP_FROM=here`. Only with
`BACKUP_FROM=repo-host` do they move to the backup server — see _Retention
lives wherever the passphrase lives_.

### Expiry is not a separate job

`expire` runs as the last step of every backup. This is on purpose: a cleanup
that has to be scheduled separately is a cleanup that eventually is not — see
`JOB_DADDY_CLEANUP` in `cronjobs/default.settings`, which is defined but has no
`CRONJOB_` counterpart and therefore never runs.

For the same reason the configuration always emits `repo1-retention-full`, even
when the setting is empty. pgBackRest without it expires **nothing**, says so
once in a log line, and then keeps every backup forever.

## The one setting that can silently lose WAL

`PGBR_ARCHIVE_PUSH_QUEUE_MAX` (default `16GB`) is the most dangerous knob in
this setup, and it is dangerous in a way that produces **no error**.

When WAL cannot be shipped — the backup server is down, the network is out,
a certificate expired — segments pile up in the spool directory. Once the pile
passes this size, pgbackrest **throws the whole queue away and reports success
to postgres**. Archiving continues from the next segment as if nothing had
happened. The backup keeps looking healthy; what is gone is the _chain_, and
with it point-in-time recovery, until the next base backup exists.

That trade is pgbackrest's own and it is defensible: better to drop the backup
than to let `pg_wal` fill the disk and stop the database. But it only makes
sense if the cap sits **near the actual disk limit**. At the old 1 GB default
it fired while tens of gigabytes were still free — an hour of network trouble
on a busy instance was enough to break the chain.

**Set it per machine, from the real free space of the `pg_wal` filesystem.**
It is the last line of defence before the disk fills, and nothing tighter.
16 GB is a compromise, not a truth.

Two things follow:

- **The gap is only detectable from the instance side.** The repository looks
  fine — it has no way to know which segments were never offered. What finds
  it is `odoo pgbackrest repo-verify`, which reads the WAL ranges out of the
  log: more than one range per `archiveId` means WAL is missing in between.
- **A queue that is filling is worth an alarm before it empties itself.**
  Watch the spool directory, not just the last backup timestamp.

`PGBR_ARCHIVE_PUSH_BATCH_SIZE` (default `256MB`) is the related knob: the
queue is only measured when a push run starts, so a very large batch size
delays the moment the cap is noticed.

## Commands

```bash
odoo pgbackrest backup --type full    # or diff / incr
odoo pgbackrest info                  # backups, sizes, WAL range
odoo pgbackrest check                 # does the whole archiving path work?
odoo pgbackrest restore               # interactive target picker
odoo pgbackrest restore --target-time "2026-05-31 14:25:00"
odoo pgbackrest restore --target-name pre_update_20260531120000
odoo pgbackrest mark [NAME]           # mark the current state to jump back to
odoo pgbackrest marks [--json]        # list those marks
odoo pgbackrest expire                # normally unnecessary
odoo pgbackrest switch-wal            # force a segment, e.g. to test archiving
odoo pgbackrest timeline show         # what changed per WAL segment (see Change timeline)

odoo pgbackrest verify                # restore drill: bring a backup up and read it
odoo pgbackrest repo-verify           # check the stored BYTES, without restoring
odoo pgbackrest envelope              # the age envelope holding area, passphrase, cert

odoo pgbackrest stanza-create         # normally done by the sidecar on startup
odoo pgbackrest stanza-upgrade        # after a postgres major upgrade
```

`odoo pgbackrest check` is the one worth running after any change. It verifies
that the repository is reachable, that the `archive_command` works, and that a
freshly switched segment really arrives — it is the command that says whether
the backups are worth anything.

### The two that check the backup itself

`check` answers "does archiving work **now**". Neither of these does, and they
answer different questions:

|               | what it does                                            | what it finds                                          |
| ------------- | ------------------------------------------------------- | ------------------------------------------------------ |
| `verify`      | brings a backup up as a real postgres and reads from it | a backup that cannot actually be restored              |
| `repo-verify` | reads the stored bytes without restoring                | gaps in the WAL chain, damaged blocks in older backups |

`verify` also fails when the newest backup is **too old** — by default more than
36 hours after it finished. A backup that restores fine but is from the day
before yesterday is exactly the failure nobody notices until it is needed. The
check happens before the restore, so a stale backup costs no restore time. On
the verify bench the limit can be set per area with `max_backup_age` (seconds)
in `stanzas`, e.g. for an area that only backs up weekly. The proof file
carries `backup_stop` and `backup_age`.

With an encrypted repository, `verify` hands the passphrase to its throwaway
containers as an environment variable. It is not part of the docker command
line, so it does not show up in the process list.

The restore itself may take one hour by default. A large area needs longer;
on the bench set `restore_timeout` (seconds) for it in `stanzas`. When the
time runs out, only the docker client is stopped — the restore container keeps
running and holds the throwaway volume. `verify` therefore names that container
and, when cleaning up, removes every container that still has the volume
mounted before removing the volume. Anything left behind anyway is written to
the proof file as `cleanup_error` — with docker's own reason, not just "volume
is in use" — and printed after the result, instead of filling the disk
unnoticed. The result of the probe itself stays as it was: a leftover volume
does not make the backup worse.

`restore_timeout` must be whole seconds greater than zero. Anything else
(`"7200"` as a string, `0`, `null`, `true`) fails the probe for that area with
"restore_timeout … ungueltig" before anything is restored.

The bench also writes `protocol-timeout` into its pgbackrest.conf, by default
3 hours. During `repo-verify` the workers read while the connection of the main
process sits idle; with pgBackRest's own default (1830 s) the repository host
gives up after about 31 minutes ("timeout after 1860000ms waiting for read",
seen on the bench as "TLS error … unexpected eof while reading"). Large areas
need longer than that. Set `protocol_timeout` (seconds) per area in `stanzas`
if 3 hours is not enough; it must be greater than 1800 (pgBackRest's
`db-timeout`), otherwise the area fails with "protocol_timeout … ungueltig"
before pgBackRest starts.

`repo-verify` itself may read one area for 4 hours (14400 s) by default. A
large area on a slow store needs longer — one area on a NAS took 14003 s and
the next week ran into the limit, which marks the area as failed although
nothing is wrong with the stored backups. Set `repo_verify_timeout` (seconds)
for that area in `stanzas`. Each bench config file is one store, so the value
can differ between the primary and the secondary store. Keep it above
`protocol_timeout`, so that pgBackRest reports its own error first. It must be
whole seconds greater than zero, like `restore_timeout`; anything else fails
the area with "repo_verify_timeout … ungueltig" before anything is read.

The bench runs pgBackRest with 4 parallel processes (`process-max=4`), for
`repo-verify` as well as for the restore probe. Behind a link with high latency
(a NAS behind a VPN, for example) that number, not the bandwidth, decides how
long a run takes: every file is a request, and only 4 are in flight. On such a
store one backup set took 499 s with 4 processes and 164 s with 16, reading the
same 440 MB. Set `process_max` globally in the bench config or per area in
`stanzas`. It must be a whole number from 1 to 999; anything else fails the area
with "process_max … ungueltig" before pgBackRest starts. More processes mean
more connections and more memory on the bench, so raise it only for stores
where the latency is the limit.

The restore probe reads from the restored cluster with `psql -U postgres`. A
cluster that was created with `POSTGRES_USER=<name>` (official postgres image)
has only that role and no `postgres`; the restore then works, but the probe
fails with `role "postgres" does not exist` and "antwortet nach 300s nicht".
For such an area set `db_user` in `stanzas`, e.g.
`"stanzas": {"git": {"db_user": "gitea"}}`. Without it the probe stays with
`postgres`. The value must be a non-empty role name without whitespace and not
starting with `-`; anything else fails the area with "db_user … ungueltig"
before anything is restored.

When the limit runs out, the pgBackRest container is stopped, not only the
`docker` client that started it. Every container of a `repo-verify` run has a
fixed name, `repo-verify-<area>-<run id>-<n>`; on a timeout (or Ctrl-C) it gets
`docker stop`, and `docker kill` if that does not work. The area fails with
"Zeitlimit … erreicht, verify abgebrochen, Pruefcontainer gestoppt". If the
container cannot be stopped, the error says "NICHT sicher gestoppt" and the
proof file carries `cleanup_error` with docker's reason, which the backup
metrics alarm on. Before this, a timed-out container kept reading — and kept
its memory — for more than an hour after the area had been given up.

Without `--stanza`, `repo-verify` checks the areas one after the other. The
proof file and the console line of each area are written as soon as that area
ends, before the next area starts — the same applies to `verify
--bench-config`. A failed or timed-out area therefore reaches the monitoring
right away, not only when all areas behind it have finished. `checked_at` and
`seconds` in the file tell when the area itself ran.

#### Incremental `repo-verify` for stores that only grow

By default `repo-verify` reads the **whole** store on every run. On a store
that never deletes anything (object lock, write-once) behind a slow link, that
run gets longer every week until it no longer fits into the night — raising
`repo_verify_timeout` only postpones that. For such a store set in the bench
config, globally or per area in `stanzas`:

```json
"repo_verify_mode": "incremental",
"repo_verify_state": "/var/lib/pgbr-bench/repo-verify-state.json"
```

Then each run:

1. reads the backup labels with `pgbackrest info`,
2. runs `pgbackrest verify --set <label>` for every set that has **never
   passed** — that reads the set's own files, the files it references in older
   sets and the WAL it needs to become consistent,
3. remembers a set in the state file **right after it passed**. A failed set
   is read again next time; when `repo_verify_timeout` runs out, the run fails
   with the open sets listed, and the next run continues where it stopped,
4. lists the WAL archive (`pgbackrest repo-ls`) and builds the WAL ranges from
   the file names, by the same rules as `verify` (a new timeline starts a new
   range, a segment stored twice is a defect and counts as missing). Only
   finished WAL files count: a `*.pgbackrest.tmp` left behind by an
   interrupted upload is ignored, as `verify` does. So `wal_gaps`,
   `wal_gaps_after_backup` and `wal_timeline_switches` mean the same as in the
   full mode (see below).

The result carries `mode`, `sets_verified`, `sets_failed`, `sets_open` and
`sets_total` in addition. One state file can hold all areas and stores; sets
that have expired drop out of it. An unreadable state file fails the run
instead of quietly starting over.

What the incremental mode does **not** cover: bytes that already passed once
are not read again, and WAL between backup sets is only checked for presence,
not for its checksum. Bit rot in old objects is then the job of the storage
itself (e.g. a regular ZFS scrub). Keep the full mode wherever a weekly full
read still fits.

The first incremental run starts with an empty state and reads every set, so
it takes as long as a full run. Run it by hand once (it can be split over
several nights, as progress is kept) before the scheduled run relies on it.

`repo_verify_mode` must be `full` or `incremental`, and `wal_segment_size`
(bytes, only needed for clusters not using 16 MiB segments) a power of two;
anything else fails the area before anything is read.

A hard abort — SIGKILL, the OOM killer, a reboot — skips the cleanup and leaves
no note. So every probe first looks for `verify_*` volumes older than 12 hours
and lists them as `leftovers` in its proof file (and in yellow after the
result), for as long as they exist. They are only reported, never deleted:
which of them may go is decided by a person. Younger ones are left alone,
because they can belong to the probe running in parallel. On the backup
machine, `zebroo-backup-metrics` counts proofs with `cleanup_error` or
`leftovers` for the alarm.

Two traps in `repo-verify`, both learned the hard way:

- **`pgbackrest verify` exits 0 even when it found problems.** The verdict is
  in the output, not the exit code.
- **A healthy repository produces no status line at all.** Code that waits for
  `status: ok` declares every healthy repository broken. Read for _problems_.

With `--log-level-console=detail` the WAL ranges appear in the log, and that is
the real prize: **more than one range per `archiveId` and timeline means WAL is
missing in between** — the only way to see a queue that was silently discarded
(see _The one setting that can silently lose WAL_). The timeline is the first
eight hex digits of the segment name. The proof file carries:

| Field                   | Meaning                                                                                                                                                         |
| ----------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `wal_gaps`              | all gaps: holes within a timeline, a hole at the switch to a newer timeline, and WAL missing at the start of a timeline's oldest backup                         |
| `wal_gaps_after_backup` | the gaps a restore would hit: behind the oldest backup that leads there, on the same timeline or on an older one. This is the number to alarm on                |
| `wal_timeline_switches` | timelines that hold WAL but no backup, and are newer than the oldest timeline with one (`archive`, `timeline`, `von`, `bis`). Not a gap, and not counted as one |
| `wal_gaps_note`         | only when the backups could not be read: then every gap counts and every further timeline is reported                                                           |

A new timeline continues the older one when it begins in the segment where the
older one ends, or in the next. If it begins later, the WAL in between is
missing and counts as a gap. A timeline that begins earlier runs parallel to
the older one; its start is no gap.

The segment names do not tell whether a parallel timeline without a backup of
its own is a promoted test copy or the instance itself after a point-in-time
restore. In doubt the check reports a gap:

- A hole inside such a timeline counts in `wal_gaps_after_backup`, if a backup
  from before its start exists. For a test copy that alarm is harmless.
- The end of such a timeline does not hide missing WAL at a later switch. A
  timeline that begins exactly at its end continues it. One that begins
  elsewhere behind the main line counts as a gap, even if it branched off
  from the parallel timeline.

Take a full backup on the timeline in use, so that the next switch is compared
with it. A gap already reported stays until the backups before it have expired.
If the main line and a parallel timeline both have backups, a new timeline is
compared with the one that reaches further.

An archive with a single unbroken range is not compared with the backups. That
the range also covers the oldest backup is left to `pgbackrest verify`.

A timeline switch has two common reasons. Either a copy of the cluster was
promoted and archived into the same repository; that side branch does no harm
to the backups, but find out who wrote it. Or the instance itself was promoted
(a restore, a `timeline jump`) and has no backup on the new timeline yet: then
take a full backup. A gap between the last backup on the old timeline and that
one counts in `wal_gaps_after_backup`, because a restore from the older backup
runs through it.

### Restoring

`restore` stops the stack, rewrites the data directory, and starts postgres so
it can replay WAL and promote.

Two differences from the old barman path worth knowing before the first time:

- **`--delta` is the default.** Only files whose checksum differs are fetched,
  which usually turns a restore from "copy the whole database" into "copy what
  changed". `--no-delta` forces a full restore, which is the right choice when
  the existing data directory is suspected corrupt.
- **There is no automatic rollback copy.** barman staged the recovery elsewhere
  and kept the old data directory; pgbackrest restores in place, which is what
  makes `--delta` fast. `--keep-previous` preserves the old directory, at the
  cost of a second full copy of the database on disk.

After a restore the timeline changes, so take a fresh full backup.

## Change timeline

Point-in-time recovery needs a point in time, and "somewhere before somebody
deleted the 25 partners" is not one. `odoo pgbackrest timeline` reads the
archived WAL and records, per segment and per transaction, **which tables
changed and how many rows** - so a target time can be picked from what
actually happened.

```bash
odoo setting PGBR_TIMELINE=1 && odoo reload && odoo up -d   # enable the cron
odoo pgbackrest timeline update      # what the cron runs (default every 5 min)
odoo pgbackrest timeline show        # one line per segment
odoo pgbackrest timeline show --since "2026-11-30 08:00" --until "2026-11-30 12:00"
odoo pgbackrest timeline show --segment 000000010000000000000042   # per transaction
odoo pgbackrest timeline show --system   # include pure cron/bus transactions
odoo pgbackrest timeline show --json     # what the zCloud portal reads
```

| Setting                           | Default       | Meaning                                                 |
| --------------------------------- | ------------- | ------------------------------------------------------- |
| `PGBR_TIMELINE`                   | `0`           | turns the cron job on                                   |
| `PGBR_TIMELINE_CRON`              | `*/5 * * * *` | schedule of `timeline update`; empty = no cron          |
| `PGBR_TIMELINE_MAX_SEGMENTS`      | `32`          | segments read per run, so a backlog catches up in steps |
| `PGBR_TIMELINE_RETURN_POINT_DAYS` | `7`           | how long a return point stays a way back (see below)    |

How it works: `update` asks postgres for the last archived segment, fetches
the new segments with `archive-get` into a temporary directory of the postgres
container and runs `pg_waldump` over them. Only the record headers are
evaluated - relation, operation, commit time. Table names come from a catalog
export (`pg_class`), model names from `ir_model`, so `res_partner` shows as
`Kontakt (res.partner)`; a table without a model shows its raw name. The
result lies under `~/.odoo/run/<project>/pgbackrest-timeline/` (`state.json`,
`models.json`, one JSON file per segment).

Know the limits before you promise anything to a customer:

- **Counts only.** No row contents, no field values, no "who". The WAL of
  `wal_level=replica` does not say which Odoo user did something, and the
  timeline does not try to guess.
- **It starts when it is switched on.** The first run takes the next segment
  after the last archived one; older WAL in the archive is not scanned
  backwards. `state.json` carries `started_at` and `first_segment`.
- **No extra WAL.** The timeline only reads. It needs no `archive_timeout`,
  which means a quiet instance fills a 16 MB segment slowly - a segment can
  span hours or days, and it appears in the timeline only once it is
  archived. Inside a segment the transactions keep their own commit time,
  so the zoom goes down to the single transaction anyway.
- **TRUNCATE has no row count.** WAL records a new file, not the rows that
  were in the old one. `VACUUM FULL`, `CLUSTER` and a rewriting `ALTER TABLE`
  look the same and are reported as `TRUNCATE`.
- **System activity is marked, not hidden.** Transactions that only touch
  `ir_cron*`, `bus_bus`, `pg_*` or `orm_signaling_*` count as system
  activity. `show` leaves them out unless `--system` is given; every changed
  table is still in the segment file.
- **A restore starts a new timeline.** The next run notes a gap
  (`reason: new timeline`) and continues on the new timeline.

On a measured Odoo 19 with demo data and crons but no users, three hours
produced 1.4 MB of WAL and 245 transactions; 235 of them were cron
bookkeeping only.

### Jumping to a point, and back

`timeline jump` is a point-in-time restore with a way back. It sets a return
point first, then restores the database to the target:

```bash
odoo pgbackrest timeline jump --target-time "2026-11-30 14:25:00+00"
odoo pgbackrest timeline jump --target-time "2026-11-30 14:25:00+00" --target-timeline 2
odoo pgbackrest timeline jump --return-point pre_jump_20261130143000   # undo the jump
```

1. `pg_create_restore_point('pre_jump_<UTC stamp>')` marks the current
   state, `pg_switch_wal()` closes its segment, and `pgbackrest check` waits
   until that segment is in the repository. The point, its timeline and the
   jump target go into `return_points.json`. If any of this fails, nothing is
   restored.
2. The restore runs as `odoo pgbackrest restore --target-time` does
   (the database is replaced; the filestore is not touched).

Know this before you use it:

- **Every change after the target leaves the database.** The return point
  keeps them reachable, as long as the WAL is within the retention.
- **A return point is a way back for seven days.** Every point carries its
  expiry (`PGBR_TIMELINE_RETURN_POINT_DAYS`); the timeline cron removes it
  once it is past. Gone means gone as a way back: it is listed no more and
  `--return-point` refuses it. The WAL behind it stays in the archive until
  the repository retention ends - pgBackRest expires whole backups, never a
  single point.
- **The target is inclusive.** pgBackRest restores up to and including the
  transactions committed at the target time, so the commit time of a
  transaction from `show --segment` means "the state right after it".
- **Give the zone.** The statistics are UTC; `+00` makes the target UTC
  too. Without a zone the target is read in the container's time zone.
- **After an earlier jump, name the timeline.** Postgres then writes on a new
  timeline, and a point from before the jump is only reachable with
  `--target-timeline` - the first eight hex digits of the segment name it was
  picked in. A return point carries its timeline, so `--return-point` needs
  no `--target-timeline`. Only return points this machine wrote are
  accepted.
- **The filestore stays as it is.** Attachments created after the target
  remain as files without a database record.

## Encryption

Two different questions, two different answers.

**In transit: always.** The connection to a repository host is TLS 1.3 with
mutual certificates - the instance proves itself with its client certificate,
the server with its own. A TCP/SNI passthrough in between does not terminate
it, so the encryption is genuinely end to end.

**At rest: only if you set a passphrase.** Without `PGBR_CIPHER_PASS` the
repository is plain zstd. The manifest is readable text and every data file
unpacks with `zstd -d`:

```
$ head -c 120 .../backup.manifest
[backup]
backup-archive-start="00000002000000000000000C"
backup-label="20260825-195522F"

$ od -c .../pg_data/base/1/1255.zst
0000000  ( 265   / 375 ...            <- zstd magic, not encryption
```

With a passphrase, the same files:

```
0000000   S   a   l   t   e   d   _   _ ...
```

Manifest, data files and WAL segments alike.

That matters whenever the storage under the backup server is not yours - as
with a rented NFS share, where "nobody can get at it" is not an argument.

### Where the passphrase lives

**On the Odoo machine, not on the backup server.** The pgBackRest guide is
explicit that encryption is _always performed client-side_: the backup server
stores ciphertext and never learns the passphrase. So a compromised backup
server - or a curious storage provider - gets nothing.

One passphrase **per area**, so one customer's key cannot open another's.
`pgbackrest-area create <name>` on the backup server issues it, shows it
**once**, and stores it nowhere, the same discipline the old restic repo keys
had. It belongs in the hosting record before the first backup runs.

> **Two things that bite.**
> Lose the passphrase and the backup is worthless - there is no recovery path.
> And it **cannot be switched on later**: pgBackRest cannot convert an existing
> repository, so the stanza has to be created fresh and the history starts
> over. Decide before real data goes in.

`odoo reload` prints a red warning when a repo host is configured without a
passphrase, because that is the case where unencrypted data leaves the machine.

## Enrolment

Getting a machine onto the backup server by hand means moving three files and a
passphrase around. The passphrase is the one value that cannot be replaced
afterwards, so chat and copy-paste are exactly the wrong tools for it.

```
odoo pgbackrest register
```

The first call files a request. Someone approves it - in the mask at
`https://enroll.backup.zebroo.de/`, on the backup server with
`pgbackrest-enroll approve <id>`, or on this machine with `register
--approve` plus the enrolment secret. Only then do the client certificate and
the passphrase come into existence.

The service hands them out only once the envelope with the passphrase lies at
the project in hosting.zebroo.de. That is the same condition on all three
ways and it is not a checkbox: a passphrase that lives solely on the machine
being backed up is worthless in the one situation backups exist for.

One approval covers **both streams**: the database goes to the pgBackRest
repository, the filestore to the write-only receiver beside it. A machine that
only backs up its database is a machine whose restore is missing every
attachment, so both are issued together.

Calling `register` again then collects everything: `ca.crt`, `client.crt` and
`client.key` land in `$HOST_RUN_DIR/pgbackrest/cert/` (the key at 0600, which
pgBackRest insists on), and `PGBR_STANZA`, `PGBR_REPO_HOST`,
`PGBR_REPO_HOST_PORT`, `PGBR_CIPHER_TYPE`, `PGBR_CIPHER_PASS`,
`PGBR_BACKUP_FROM` and `RUN_PGBACKREST` go into the settings - plus
`OFFSITE_WO_URL`, `OFFSITE_REST_USER`, `OFFSITE_REST_PASSWORD` and
`OFFSITE_WO_RECIPIENT` for the filestore stream. If the server supplies no
public age key, that stream deliberately stays **off**: switching it on without
a key would upload attachments in the clear. Then:

```
odoo reload && odoo up -d && odoo pgbackrest check
```

Two properties are worth knowing:

- **Handed out exactly once.** After delivery the server deletes the passphrase
  from its own state; a second call answers `delivered` and nothing else. If
  the machine loses it before `odoo reload`, it comes from 1Password - not from
  the backup server, which only ever stores ciphertext.
- **Nothing has to be pinned.** The enrolment service carries a publicly issued
  certificate, so there is a chain to verify against. Our own CA still matters -
  but only for the repository connection, and it arrives with the credentials.

The service also files an age-encrypted envelope of the credentials on the
backup server. Encrypted against a _public_ key whose private half is in
1Password, so the server can write it but never read it - which is what makes
it safe to attach to the project record in hosting.zebroo.de.

The approval screen is reachable from the VPN and the LAN only; from anywhere
else it answers 404, so it is not apparent from outside that there is a screen
with a password at all. The client API (`/api/request`, `/api/status`) stays
public - it authenticates itself with the request number and pickup token.

## One version, everywhere

pgBackRest requires the **same version on every host that touches a
repository** — client and repository server alike. On a mismatch archiving and
backups stop:

```
[ProtocolError] expected value '2.59' for greeting key 'version' but got '2.50'
```

**The host distribution does not matter.** pgbackrest never runs on the host
here — it runs in our images, the sidecar (`ubuntu:24.04`) and the postgres
images (Debian). Ubuntu 20.04, Debian, Arch or RHEL underneath makes no
difference to what version is in play. Exactly one thing decides it:

```
PGBR_VERSION=2.59.1
```

It is a build argument for **both** images, pinned as `pgbackrest=<version>-*`
— the wildcard because the pgdg package revision is distribution-specific
(`2.59.1-1.pgdg24.04+1` vs `2.59.1-1.pgdg110+1`) while the upstream version is
what has to match. Left empty, a project installs unpinned, which is what
happens on projects without pgBackRest.

The backup server is the one host where pgbackrest **is** installed natively,
so it has to be upgraded in the same window. There the pgdg apt repository
supplies the matching build.

`odoo pgbackrest check` reports the version and complains loudly when the two
containers disagree — which is what happens when `PGBR_VERSION` changed and
only one image was rebuilt.

> **Upgrading:** change `PGBR_VERSION`, `odoo reload && odoo build postgres
pgbackrest`, and `apt install pgbackrest=<version>-*` on the backup server —
> in one window. The repository format is stable across 2.x, so it is only the
> binaries.

## Settings are named `PGBR_*`, never `PGBACKREST_*`

pgBackRest reads its **own** options from the environment with a `PGBACKREST_`
prefix — `PGBACKREST_REPO_HOST` is the option `repo-host`, `PGBACKREST_BUNDLE`
is `bundle`. zodoo exports every setting into every container, so a setting by
such a name is handed straight to pgbackrest as one of its own options:

```
ERROR: [031]: option 'repo-host-type' requires an index
WARN: environment contains invalid option 'bundle'
```

The ones that fail are the harmless half. `compress-type`, `process-max` and
`archive-async` _are_ valid options, and those silently override the
configuration file. Hence `PGBR_*`. `RUN_PGBACKREST` and the `CRONJOB_PGBACKREST_*`
entries do not collide and keep their names.

## Update guard

`PGBR_GUARD_UPDATE=1` makes every `odoo update` set a named restore point
first, and offers to rewind to it if the update fails. The marker's WAL segment
is switched and verified as archived before the update starts — an unarchived
marker cannot be recovered to.

```text
pgBackRest update safepoint set: pre_update_20261130120000
Filestore mark set: <ODOO_FILES>/filestore/.<db>.mark-pre_update_20261130120000
```

### The filestore goes back too

Attachments live outside the database. Rewinding only the database would leave
the filestore on the post-update state: files the update removed are missing,
files it added are orphaned. So right after the restore point the guard takes a
**filestore mark** — a hardlink copy of `filestore/<db>` next to it. Attachment
files are named after their content and never changed in place, so the mark
costs directory entries only, no data, and is done in about a second even for
large filestores.

`odoo pgbackrest restore --target-name <marker>` — interactive after a failed
update, or non-interactive as `odoo -f pgbackrest restore --target-name
<marker>` — swaps the mark back in once the database restore has succeeded and
before Odoo starts again. Restores by `--target-time` or to a backup leave the
filestore alone.

| Directory (in `<ODOO_FILES>/filestore/`) | What it is                                    | Removed                                                                 |
| ---------------------------------------- | --------------------------------------------- | ----------------------------------------------------------------------- |
| `.<db>.mark-<marker>`                    | the filestore at the restore point            | after the next successful update (update guard markers only, see below) |
| `.<db>.failed-<marker>`                  | the filestore a rollback replaced, to inspect | after the next successful update                                        |

If the mark cannot be taken (no host-side filestore, a legacy `<db> ->
_common` symlink — run `odoo filestore unshare` —, a filesystem without
hardlinks), the update still runs and says so; a later rollback then rewinds
the database only and prints `FILESTORE NOT REWOUND` in red.

This includes projects on the standard image (`ODOO_STANDARD_IMAGE=1`): their
filestore lives in the named volume `odoo-standard-data`, which the host CLI
cannot reach, so there the guard protects the database only.

## Marks set by hand

The same safety net on demand, for instance before a data import or a
configuration change on a stage or production instance:

```bash
odoo pgbackrest mark before_import    # name optional, default mark_<timestamp>
odoo pgbackrest marks                 # oldest first; --json for scripts
odoo -f pgbackrest restore --target-name before_import
```

`mark` stops web, cron and queue workers for a few seconds, sets a named
restore point (switched and checked as archived, like the update guard), takes
a filestore mark and starts the workers again. It prints

```text
pgBackRest mark set: before_import
```

and, if the filestore could not be marked, a red `DATABASE ONLY` line — the
same cases as above, including every project on the standard image.

Names are 1–63 characters of letters, digits, `_` and `-`. The prefix
`pre_update_` belongs to the update guard and is refused. A mark needs at
least one backup in the repository; without one there is nothing to recover
from.

The marks are recorded in `<HOST_RUN_DIR>/pgbackrest/marks.json`, together
with the label of the newest backup at that moment. A restore to a mark starts
from that backup — pgbackrest would otherwise pick the newest one, which for
an older mark lies after the restore point.

What to know before jumping back:

- **Everything after the mark is gone**, in the database and in the filestore.
  The replaced filestore stays as `.<db>.failed-<name>` until the next
  successful update.
- **Later marks are dropped.** After the restore postgres runs on a new
  timeline; restore points set later on the old one cannot be reached any
  more. zodoo removes them from the list and says so in yellow.
- **The mark itself stays.** Its filestore mark is taken again after the swap,
  so the same mark can be jumped back to a second time.
- Marks set by hand are **not** removed by a successful update. They cost
  directory entries only, but they keep files alive that the instance has
  deleted since.

## Migrating from barman

The barman catalogue is **not** migrated. pgbackrest starts a fresh stanza with
its own history.

```bash
odoo setting RUN_BARMAN=0
odoo setting RUN_PGBACKREST=1
odoo reload && odoo up -d
odoo pgbackrest backup --type full
odoo pgbackrest check
```

Keep the barman volume until that first backup is verified. A project that still
carries `RUN_BARMAN=1` gets a loud message at `odoo reload`: the service no
longer exists, so nothing would fail and nothing would log — it would surface on
the day somebody needs a restore.

## Offsite

The offsite path reads this repository read-only and pushes it to a write-only
receiver, encrypted to a public key. See
[11-offsite-backup.md](150-offsite-backup.md).
