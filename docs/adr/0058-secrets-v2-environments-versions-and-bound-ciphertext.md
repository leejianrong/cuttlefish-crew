# ADR-0058: Secrets v2 adds environments, versions and context-bound ciphertext to the store

- Status: Accepted
- Date: 2026-12-08
- Deciders: Jian (card CUT-320, epic CUT-E31), development agent

## Context

ADR-0006 gave cuttlefish an encrypted store with two scopes, a project and a shared fallback, and one Fernet key
in `CUTTLEFISH_SECRETS_KEY`. Jian runs [dopbase](https://github.com/dophq/dopbase) beside it today and wants one
store, not two, that he can also edit from a phone. dopbase's model is project > environment > secret, with a
version per write, import and export, file secrets, `run` with injection, names-only agent access, a hash-chained
audit log and encrypted backups. Its single sign-on, groups and team roles are for teams and are skipped here.

## Decision

Copy dopbase's feature set into `cuttlefish.secrets`, in the order of the cards under CUT-E31, keeping
ADR-0006's boundaries: values are decrypted only inside the delegation task, never returned from a task, never in
the journal.

- **Environments.** A secret lives at `scope / environment / name`. The environment defaults to `default`, so every
  existing row is the `default` environment of its scope. A goal or a role picks an environment; the shared scope
  still falls back, within the same environment name, then `default`.
- **Versions.** Each write adds a row with the next version number. Reads use the highest version. History lists
  versions (no values); rollback writes the old value as a new version rather than deleting newer ones.
- **Bound ciphertext.** The value is wrapped with scope, environment, name and version before Fernet encrypts it,
  and a read checks them. A ciphertext copied to another row fails to decrypt. Fernet stays; no new dependency.
- **Key.** `CUTTLEFISH_SECRETS_KEY` still works. `CUTTLEFISH_SECRETS_KEY_FILE` may name a file instead, read at
  open and expected at mode 0600. The key is never printed or logged.
- **Migration.** Opening an old `secrets.db` adds the new columns in place and sets environment `default` and
  version 1. No re-encryption is needed for reads; a row is re-wrapped with its context on its next write. Old
  rows read without the context check until rewritten, and that is logged once per open.
- **File secrets, run, grants, audit, backup** follow in their own cards. Audit lines hold names, device and time,
  never values. Backups use their own passphrase, not the store key.

## Consequences

- The dashboard and CLI gain an environment selector; old projects see no change.
- dopbase can be retired here once its export is imported (CUT-323).
- Injected values are plain text in the agent's process, as in dopbase and ADR-0006. `--only` and per-role grants
  narrow what reaches it; they are not a boundary against something that can run `cuttlefish secrets run` again.
- A rollback never erases a later value; deleting history is a separate, explicit act.
