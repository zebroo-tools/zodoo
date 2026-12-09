# Installation

## Prerequisites

- **Docker** (Docker Desktop on Mac, Docker Engine on Linux)
- **git**
- **Python 3.10–3.14** — CI runs the test suite against every one of them and
  a release requires all of them to be green. 3.10 is in there because Ubuntu
  22.04 still ships it. On macOS the installer pins the version from
  `darwin_python_version` (3.12).

  A detail about 3.10: `PYTHONSAFEPATH` only exists from 3.11 on and older
  interpreters ignore it silently, so the unit test that proves the shadowing
  protection is skipped there. That does **not** mean cron jobs are
  unprotected: the cron container builds its own venv with `python3.11`
  (`common_snippets/python311` + `common_snippets/zodoo`) and runs `odoo` from
  it, independently of the python on the host. The protection matters because
  the wrapper invokes `python3 -m zodoo`, and `-m` puts the current directory
  on `sys.path` — with `cd /opt/src` a file named like a stdlib module
  (`inspect.py`, `grp.py`, …) in the project directory would shadow the real
  one and kill every cron job of that instance.

- **pipx** (for isolated CLI tool installation)

On macOS:

```bash
brew install git pipx rsync
brew install --cask docker
```

On Ubuntu/Debian:

```bash
sudo apt-get install git pipx rsync docker.io docker-buildx docker-compose-v2
```

`docker-buildx` is easy to miss and hard to diagnose: Docker 29 (Ubuntu 26.04)
enables BuildKit by default but the `docker.io` package does not pull buildx in.
`odoo build` then aborts with "BuildKit is enabled but the buildx component is
missing or broken", the base image is never built, and the next step tries to
pull it from Docker Hub — which surfaces as a misleading
`pull access denied ... odoo_base_<version>_...`.

## Install zodoo

One-liner installer (installs zodoo CLI + clones zodoo images to `~/.odoo/images`):

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/zebroo-tools/zodoo/refs/heads/main/install.sh)
```

This installs the `odoo` command via `pipx` and sets up `~/.odoo/images/`.

On Linux the installer also writes a small block to the **top** of
`~/.bashrc`, between `# >>> zodoo PATH >>>` and `# <<< zodoo PATH <<<`.
It puts the pipx bin dir (usually `~/.local/bin`) on `PATH` before the
"not running interactively" guard of the default `~/.bashrc`, so remote
commands like `ssh host 'odoo --version'` find `odoo` without an
`export PATH=...`. `odoo setup reinstall` keeps the block in place; running it
again changes nothing. Since zodoo 12.13.1, `odoo setup upgrade` writes the
block too. Do not edit the block by hand.

An upgrade that starts on a version before 12.13.1 does not write the block:
`odoo setup upgrade` runs the code of the installed version, and that code does
not know the block yet. Run `odoo setup ensure-path` once after that upgrade.
The next upgrade to a newer release also writes it.

## Optional: Passwordless sudo for dev machines

Required for btrfs/zfs snapshots and some file operations:

```bash
cat << 'EOF' > /etc/sudoers.d/odoo
Cmnd_Alias ODOO_COMMANDS_ODOO = /usr/bin/find *, /var/lib/zodoo_env/bin/odoo *, /usr/bin/btrfs subvolume *, /usr/bin/mkdir *, /usr/bin/mv *, /usr/bin/rsync *, /usr/bin/rm *, /usr/bin/du *, /usr/local/bin/odoo *, /usr/bin/btrfs subvol show *, /usr/sbin/gosu *
odoo ALL=NOPASSWD:SETENV: ODOO_COMMANDS_ODOO
EOF
```

## Verify installation

```bash
odoo --version
odoo --help
```

## Shell tab completion

```bash
odoo completion -x >> ~/.bashrc   # bash
odoo completion -x >> ~/.zshrc    # zsh
source ~/.bashrc
```

## Upgrade zodoo

```bash
odoo upgrade
```

This pulls the latest `~/.odoo/images` from git and reinstalls the `zodoo` package.

## Cleanup / Reinstall

If you had a previous installation (e.g. old "wodoo"):

```bash
rm -Rf ~/.odoo/images
bash <(curl -fsSL https://raw.githubusercontent.com/zebroo-tools/zodoo/refs/heads/main/install.sh)
```

## Python inside the Odoo container

The Python on the host (see Prerequisites) and the Python inside the Odoo
container are independent. The container gets a prebuilt interpreter
`zodoo/python:<version>-<arch>` from the zodoo registry. Without a setting
zodoo picks the default for the Odoo version, for Odoo 17 – 20 that is
3.12.11. Choose another one per project:

```bash
odoo setting ODOO_PYTHON_VERSION=3.13.13
odoo reload
odoo build
```

Snapshot as of 2026-11; the check itself always reads the project's
`odoo/release.py`, so this table can lag behind newer Odoo releases.

| Odoo | Python range of the Odoo source | Default | Tested with zodoo |
| ---- | ------------------------------- | ------- | ----------------- |
| 19   | 3.10 – 3.14                     | 3.12.11 | 3.12, 3.13        |
| 20   | 3.12 – 3.14                     | 3.12.11 | 3.12, 3.14        |

The range comes from `MIN_PY_VERSION` and `MAX_PY_VERSION` in
`odoo/release.py` of the project. `odoo reload` reads both values and aborts
with a message when `ODOO_PYTHON_VERSION` is outside the range. Odoo itself
only warns above `MAX_PY_VERSION`; zodoo aborts, because the pinned
requirements of that Odoo checkout are not built for a newer Python. Older
19.0 checkouts still say `MAX_PY_VERSION = (3, 13)`: update the Odoo source
before you switch such a project to 3.14. Odoo 18 and older are only used
with their defaults; their release.py has no range, and zodoo only enforces
the minimum of 3.10 for Odoo 17 and 18.

Some pins in Odoo's `requirements.txt` do not build on a newer Python. zodoo
rewrites the known ones for the base image and the project layer, only for
the Python release that needs it: on Python 3.14 `libsass==0.22.0` becomes
`libsass==0.23.0` (the 0.22.0 sdist uses an `ast` API that 3.14 removed).

A version that is not in the registry yet is built with
`odoo docker build-pythons <version>` (both architectures, then pushed).

## Why the base images are pinned to old distributions

Each Odoo generation gets a base of its own era, and that is deliberate — old
Odoo needs old Python:

| Odoo       | base              |
| ---------- | ----------------- |
| 11         | `debian:buster`   |
| 12, 13, 14 | `debian:bullseye` |
| 15 – 20    | `ubuntu:22.04`    |

Moving 12–14 to bookworm is not a hardening step, it is a break: bookworm
ships Python 3.11, and Odoo 12 (2018) does not run on it. **"Get off the old
distribution" is the wrong goal for these images.**

### What actually breaks, and when

Not the running container — the **build**. When Debian moves a release out of
`deb.debian.org` into `archive.debian.org`, every `apt-get` in that image
starts failing with _"does not have a Release file"_.

That has already happened to **buster**: the bare `debian:buster` image cannot
`apt-get update` any more. `odoo/config/11` survives because it rewrites its
sources first — the recipe is at the top of its Dockerfile:

```dockerfile
RUN sed -i 's|deb.debian.org|archive.debian.org|g' /etc/apt/sources.list && \
    sed -i 's|security.debian.org|archive.debian.org|g' /etc/apt/sources.list && \
    echo 'Acquire::Check-Valid-Until "false";' > /etc/apt/apt.conf.d/99no-check-valid-until && \
    apt-get -o Acquire::Retries=3 update
```

`Check-Valid-Until "false"` is not optional: the Release files in the archive
are expired by definition, and apt refuses them without it.

### bullseye: do not switch yet

Checked on 07.09.2026:

|                                                        |                            |
| ------------------------------------------------------ | -------------------------- |
| `deb.debian.org` bullseye + bullseye-security          | 200 — still served in full |
| `archive.debian.org/debian` bullseye, bullseye-updates | 200                        |
| `archive.debian.org/debian-security` bullseye-security | **404 — not archived yet** |

So the live mirror is complete and the archive is not. Applying the buster
recipe to bullseye **today breaks the build** — `apt-get update` returns 100
because the security suite disappears. Verified, not assumed.

Flip it when `deb.debian.org` stops serving bullseye, and check the security
suite separately at that moment: it may still have to point at
`security.debian.org` for a while.

### A trap worth knowing

`odoo/config/11` line 151 adds a source as `/etc/apt/sources.list.d/dmtx` —
**without a `.list` suffix**. apt only reads `*.list` (and `*.sources`) there,
so the line has never had any effect; `libdmtx0b` comes from buster main
instead. Measured: without the suffix apt never mentions the URL and returns 0,
with it the URL appears three times and apt returns 100.
