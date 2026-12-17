# Source-host scripts (draft)

These scripts implement the *source-host* side of the pull-backup
design in `../pull-backup-threat-model.md` (section 3). They do **not**
belong to either RPM in this repo (`nspawn-vault` / `nspawn-vault-web`) -
they run on the customer/nspawn-cockpit host being backed up, not on the
vault. `engine/README.md`'s "Trust the vault's key" step and `../CLAUDE.md`
reference this path; this directory is where that reference actually lives.

This is a first draft, manually installed - a toggle in cockpit-nspawn
itself to automate this is future work (see `pull-backup-threat-model.md`
section 7), not built yet.

## What each file does

- **`dispatch.sh`** - the forced SSH command itself. Whitelists exactly
  `pre-snapshot <name>`, `snapshot-db <name>`, `list-capabilities <name>`,
  `restore-after-backup <name>`, and a read-only rsync of one container's
  live tree under `/var/lib/machines/<name>/`. This is the actual
  access-control boundary - read it before changing anything else here.
- **`pre-snapshot.sh`** - optional, generic pre-snapshot hook: runs one
  operator-defined command *inside* the container via `systemd-run
  --machine=` right before the pull, for services with their own backup
  tooling (FreeIPA's `ipa-backup`, `pg_dump`, etc.) that `snapshot-db.sh`
  doesn't cover. No-ops if the container has no hook file configured (see
  `example.hook`) - that's a normal case, not an error. Falls back to
  `nsenter` when the container has no systemd of its own to connect to
  (e.g. a `Boot=no`/`ProcessTwo=yes` container running a distro with no
  systemd inside, such as CentOS 7) - see the `run_in_container()` comment
  in the script. Override `HOOK_TIMEOUT_SEC` (default 600) if a hook
  legitimately needs longer, since the `nsenter` path has no timeout of
  its own.
- **`snapshot-db.sh`** - best-effort application-consistent MariaDB dump,
  run *inside* the container via `systemd-run --machine=`, so the DB
  password never has to leave this host. No-ops if the container has no DB
  credentials file configured (see `example.cnf`) - that's a normal case,
  not an error. Same `nsenter` fallback and `HOOK_TIMEOUT_SEC` override as
  `pre-snapshot.sh`, for the same reason.
- **`list-capabilities.sh`** - lists Linux file capabilities (`setcap`)
  under the container's conventional system binary directories, so the
  vault can reapply them locally after its own rsync pull (which doesn't
  preserve them - see `pull-backup-threat-model.md`'s capabilities section
  for why `rsync -X` can't be used for this instead). Same `nsenter`
  fallback as `pre-snapshot.sh`/`snapshot-db.sh`, for the same reason.
  Read-only, no-ops
  (produces no output) if the container has no capability-bearing files -
  that's a normal case, not an error.
- **`restore-after-backup.sh`** - cleanup, always run by the vault's
  `pull.sh` after the pull whether it succeeded or failed. Removes the
  temporary DB dump `snapshot-db.sh` left inside the container.
- **`example.cnf`** - template for the per-container DB credentials file.
- **`example.hook`** - template for the per-container pre-snapshot hook file.

## Install

On the source host, as root. (Moved from `/usr/local/lib/nspawn-pull/` to
`/usr/libexec/nspawn-pull/` 2026-12-17 - github.com/realmcuser/cockpit-nspawn
issue #2. A host set up before that date still works via a compat symlink
at the old `dispatch.sh` path; use the new path for a fresh setup.)

```bash
mkdir -p /usr/libexec/nspawn-pull
cp dispatch.sh pre-snapshot.sh snapshot-db.sh list-capabilities.sh restore-after-backup.sh /usr/libexec/nspawn-pull/
chmod 755 /usr/libexec/nspawn-pull/dispatch.sh \
          /usr/libexec/nspawn-pull/pre-snapshot.sh \
          /usr/libexec/nspawn-pull/snapshot-db.sh \
          /usr/libexec/nspawn-pull/list-capabilities.sh \
          /usr/libexec/nspawn-pull/restore-after-backup.sh

# Trust the vault's key, forced through dispatch.sh - replace with the
# real public key from /root/.ssh/nspawn-vault.pub on the vault:
echo 'restrict,command="/usr/libexec/nspawn-pull/dispatch.sh" ssh-ed25519 AAAA... root@vault.example.com' \
    >> /root/.ssh/authorized_keys

# Only if this container has a DB to dump:
mkdir -p /etc/cockpit-nspawn/pull
cp example.cnf "/etc/cockpit-nspawn/pull/<container-name>.cnf"
chmod 600 "/etc/cockpit-nspawn/pull/<container-name>.cnf"
# edit user=/password= to match a real DB account with dump privileges

# Only if this container needs a pre-snapshot command (ipa-backup, pg_dump, ...):
cp example.hook "/etc/cockpit-nspawn/pull/<container-name>.hook"
chmod 600 "/etc/cockpit-nspawn/pull/<container-name>.hook"
# edit the command to whatever this container actually needs
```

`rrsync` ships with the `rsync` package itself - if `which rrsync` comes up
empty, it's usually at `/usr/share/doc/rsync/support/rrsync` (copy/symlink
it onto `$PATH`, e.g. `/usr/local/bin/rrsync`).

## Known limitations (draft)

- No filesystem-level snapshot of the container's tree - rsync reads the
  *live* directory (this matches the "start simple" recommendation in
  `pull-backup-threat-model.md` 3.3; a btrfs subvolume snapshot as a source
  for rrsync is the suggested next step if a container's files themselves
  need atomic consistency beyond what `snapshot-db.sh`'s DB dump already
  gives the database contents).
- No locking against two concurrent pulls of the *same* container (e.g. two
  vaults both configured to pull the same host) - both would run
  `snapshot-db.sh`/`mysqldump` concurrently into the same dump file path.
  Fine for the current single-vault deployment, worth revisiting before a
  second vault is pointed at the same source host.
- `dispatch.sh`'s `NAME_RE` must stay in sync with
  `web/backend/vault_config.py`'s `_CONTAINER_NAME_RE` - they're the two
  ends of the same trust boundary, drifting apart would either reject valid
  names or (worse) accept something the other side wouldn't have.
