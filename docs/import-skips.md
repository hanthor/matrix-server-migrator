# Reviewed import skips

`import-synapse` counts every row it does not carry, by reason, in the
checkpoint report under `domains.<name>.skipped`. This page reviews the
categories from the `reilly.asia` import (issue #21). All five are intentional;
none needs an importer change or a re-import.

The review read the importer source at the production commit, Spindle
[`26496c9`](https://github.com/tuna-os/spindle/blob/26496c9a64f40ead6d5e8b44a6ecdc3c2c15b8d7/crates/spindle-server/src/import/synapse/full.rs).
The counts are those reported in issue #21; the checkpoint and the Synapse
database are private and were not read again for this review.

| Domain | Rows | Checkpoint reason | Decision |
| --- | ---: | --- | --- |
| `receipts` | 3,694 | `the user is no longer joined to the room` | Intentional |
| `receipts` | 497 | `the event it points at was not imported (outlier or outside retained history)` | Intentional |
| `one_time_keys` | 150 | `no device row` | Intentional |
| `cross_signing_signatures` | 64 | `the signed key is not in Synapse either (a deleted device or replaced key)` | Intentional |
| `devices` | 18 | `hidden: Synapse's placeholder row for a cross-signing key` | Intentional |
| `users` | 1,361 | `note: imported, appservice namespace (count only)` | Not a skip: the accounts are imported |

## Why each is safe

**Receipts, user no longer joined.** Synapse keeps a receipt after its user
leaves. Spindle accepts receipts from joined members only, and the importer
uses that same path. The rows can belong to local or remote users. A user who
rejoins starts without the old receipt; unread counts then start at the new
membership event.

**Receipts, event not imported.** Spindle stores a receipt as a position in the
room's log, so one that points at an event outside the log has no position to
store. The effect is limited to read state: until that user reads the room
again, their unread count can be too high, or another member's read marker can
be missing. The private `m.fully_read` marker is account data and is imported
separately.

**One-time keys.** These belong to devices without an imported `devices` row,
normally devices the user deleted. Nobody can use such a key: handing one out
would encrypt to a device that no longer exists. Keys of existing devices are
imported, and clients upload more when their supply runs low.

**Cross-signing signatures.** Each signs a device key or cross-signing key that
was not imported because Synapse no longer has a current copy. There is nothing
to attach the signature to. Spindle's
[full-import rehearsal](https://github.com/tuna-os/spindle/blob/26496c9a64f40ead6d5e8b44a6ecdc3c2c15b8d7/docs/evidence/m5-full-import-rehearsal.md)
broke down the same total: 61 for deleted devices, 3 for a replaced master key.
Signatures on current keys are imported and read back.

**Hidden devices.** Synapse adds a hidden `devices` row for each cross-signing
key, to stop a device from taking the same ID. They are not sessions. The keys
themselves come from `e2e_cross_signing_keys` and are checked in the
`cross_signing_keys` domain.

**Appservice users.** The importer counts these accounts for information and
imports them like any other. Zero configured appservices is the expected state:
the rehearsal identified 1,360 deactivated accounts as `telegramgo` bridge
puppets, and deactivated puppets need no running bridge. They keep their
profiles and stay deactivated, so old messages still show names. No one needs
an appservice registration to read that history. Two consequences:

- Spindle does not store Synapse's `appservice_id`, so the accounts are
  ordinary accounts there. Bringing the bridge back means registering it in
  Spindle's `[appservices]` configuration and rehearsing how it takes over the
  deactivated puppets.
- The namespace count is one higher than the puppet count. The extra account is
  probably the bridge's own bot, but the available evidence does not name it.
  It has an unguessable password unless one was supplied to the import. Find
  it in the retained Synapse database, and deactivate it in Spindle if it is
  still active and unused:

```sql
SELECT name, appservice_id FROM users
WHERE appservice_id IS NOT NULL AND COALESCE(deactivated, 0) = 0;
```

## Checking another import

The migration gates do not fail on skipped rows, and read-back validation
passes over them. List them from the checkpoint after each import:

```sh
jq -r '.domains | to_entries[] | .key as $domain
  | (.value.skipped // {}) | to_entries[]
  | [$domain, .value, .key] | @tsv' "$MIGRATOR_CHECKPOINT"
```

These decisions cover the reasons above, not every reason the importer can
report. Review any other reason, or a much larger count, before cutover. A dry
run does not report the receipt or signature skips, because the importer finds
them only when it writes. Keep the Synapse database: it is the only copy of the
skipped rows.
