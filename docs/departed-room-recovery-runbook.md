# Departed-room recovery runbook

How an operator recovers the archived departed rooms into Spindle. No real
departed room has been recovered, and this sequence has not been run. The
[design](departed-room-recovery-design.md) explains the classes and limits.
**Do not touch production until the rehearsal in step 4 passes.**

## Before you start

You supply these values; this repository does not record them:

- the restored source's connection string and, if needed, its password
- `stream_high_water` from the capture's `source_high_water` marker
- the Spindle config of the rehearsal copy and of the real target
- how to stop, start and isolate each Spindle runtime, and where to run a
  command against its store
- the real target's base URL and an admin token, for a backup while it runs
- how a test client signs in as a departed user on the rehearsal copy
- new private paths for the handoff, bundle, reports and backups

Use one Spindle build for `plan`, `apply` and the server started afterwards:

- It needs the `synapse-import` feature. Release builds have it.
- It **must include [tuna-os/spindle#1312](https://github.com/tuna-os/spindle/pull/1312)**,
  which keeps recovered history from being sent to push and application
  services. Check the revision of the build that is actually deployed; do not
  assume it. If it is older, upgrade first.

The handoff, bundle and reports name rooms and users. Keep them private.

A Spindle backup is a **secret**: it holds every row of the store, including
the server's signing key. So do a store restored from it and any copy of
either. Restrict access to all of them, wherever they are kept. Run
`umask 077` in each shell that writes one.

## Who runs each command

Run every `spindle` command that opens a store (`backup`, `restore`, `apply`
and `verify-media`) as the user that store's server runs as, on the rehearsal
copy and on the real target. These commands write to the store, and files made
by another user can stop the server from starting. Copy media as that user too,
or preserve its ownership.

The handoff, bundle and backups are readable only by the user who made them.
Before another user's command reads one, give that user ownership of it (for
the handoff, the directory and its files) and keep the modes. Reports and new
backups need a directory that the command's user can write.

## Where `apply` runs

`apply` opens the target store and connects to the restored source itself, so
it runs where it can do both (steps 4 and 6). There:

- Run it as [the store's server user](#who-runs-each-command).
- The `postgres` connection string in `source.json` must reach the restored
  source from there. The connection does not use TLS, so keep it on a private
  path. If another string is needed, change `postgres` in a private copy of
  `source.json`, without a password, and pass that copy to `--source`.
- Export `SPINDLE_SYNAPSE_PASSWORD` if the source needs a password. The export
  in step 2 does not carry over to another shell or host.
- Set `SPINDLE_SYNAPSE_SIGNING_KEY_FILE` as you did for `plan`: the same key,
  or unset both times.
- Keep room beside the report for a temporary copy of the largest room. It is
  in a private `.spindle-recovery-*` directory, which a killed run leaves
  behind: remove it.

The node12 restore in [source restore](source-restore.md) listens only on
loopback, has no Service and has a deny-all NetworkPolicy. `apply` cannot reach
it from another pod or host. Provide a restore that `apply` can reach.

## 1. Restore and verify the frozen source

Restore the frozen capture independently of production and verify it, as in
[source restore](source-restore.md). Keep it until the recovery is finished:
`apply` reads it again, because the bundle holds no room history.

A different restore of the same dump also works. A new cluster has a new
`system_identifier`, so repeat step 2 and pass the new `source.json` to
`apply`. The existing bundle stays valid.

## 2. Write the handoff

```sh
export MIGRATOR_PG_CONN='...'       # the restored copy, no password
export MIGRATOR_SERVER_NAME=reilly.asia
export SPINDLE_SYNAPSE_PASSWORD=... # only if the copy needs one
export MIGRATOR_EXPECTED_STREAM_HIGH_WATER=...
migrator-cli recovery-handoff /private/recovery-handoff
```

## 3. Plan

The server can stay running. `plan` connects to the restored source, so it
needs `SPINDLE_SYNAPSE_PASSWORD` if the source has a password. Set
`SPINDLE_SYNAPSE_SIGNING_KEY_FILE` to the Synapse signing key file to have this
server's signatures checked.

```sh
spindle recover-synapse-rooms plan /private/recovery-handoff/source.json \
  --rooms /private/recovery-handoff/rooms.txt --output /private/recovery-bundle
```

Exit status 0 means no room needs review. 2 means the bundle is complete but a
room needs review: read why before going on. 1 means there is no bundle.

## 4. Rehearse on a disposable copy

Back up the post-cutover target while its server runs. This needs no
production stop:

```sh
umask 077
printf 'Authorization: Bearer %s\n' "$ADMIN_TOKEN" |
  curl --fail -H @- -o /private/rehearsal.backup \
    "$TARGET_URL/_spindle/admin/v1/backup/stream"
```

Restore it into an empty store that only the copy uses:

```sh
spindle restore REHEARSAL_CONFIG /private/rehearsal.backup
```

`REHEARSAL_CONFIG` has the same `server.name` as the target and its own
`[storage] path`. It must not use the production media bucket. The backup holds
no media, so `restore` lists media as missing; the history checks do not need
it.

Isolate the copy before you start it: no federation, push or
application-service delivery, and no production clients. With its server still
stopped, and with [what `apply` needs](#where-apply-runs), run:

```sh
spindle recover-synapse-rooms apply REHEARSAL_CONFIG /private/recovery-bundle \
  --source /private/recovery-handoff/source.json \
  --checkpoint /private/rehearsal-report.json
```

Then:

1. Optionally, test a resume. On the first run, interrupt the command in the
   second pass, which prints `recovery apply:` progress lines. Run the same
   command until it completes. Rooms completed before the interruption report
   `already_applied`. The unfinished room and the remaining rooms report
   `installed`. A small bundle can finish before you interrupt it.
2. After a run has completed, run the same command once more. Every room that
   was installed must now report `already_applied`.
3. Review the report, as in step 7.
4. Start the copy. Sign in as a departed user and check a recovered room that
   they have not forgotten, ideally one where others kept talking: history
   must be readable up to their departure, with nothing after it.

The rehearsal passes only if all of this does. Afterwards, delete the copy's
store and `rehearsal.backup`, or keep them as secrets.

## 5. Stop the runtime and back up the real target

Stop the server first. `apply` refuses to run beside it, and `spindle backup`
needs the store to itself. A backup taken now also holds every accepted write.

```sh
umask 077
spindle backup TARGET_CONFIG /private/pre-recovery.backup
```

**An applied room cannot be removed.** This backup is the only way back.
Verify it before going on: `spindle restore CONFIG FILE` with a config that
points at a new, empty store must succeed. Delete that store afterwards. Keep a
copy of the backup off the host. Both copies are secrets.

### Roll back

`spindle restore` refuses a store that already holds data. With the server
stopped:

1. Move the current store directory aside, or point `[storage] path` in the
   target config at a new, empty directory. Keep the old directory.
2. Run `spindle restore TARGET_CONFIG /private/pre-recovery.backup`.
3. Keep the existing media: the backup holds rows only. With `[storage.s3]`,
   leave the bucket settings as they are. Otherwise media is in the `media`
   directory inside the old store directory: copy it into the new one.
4. Run `spindle verify-media TARGET_CONFIG`. Then apply again (step 6) or start
   the server without the recovery.

This discards every write made after the backup.

## 6. Apply

With the server still stopped, and with
[what `apply` needs](#where-apply-runs):

```sh
spindle recover-synapse-rooms apply TARGET_CONFIG /private/recovery-bundle \
  --source /private/recovery-handoff/source.json \
  --checkpoint /private/recovery-report.json
```

The first pass checks every room and writes nothing to the target. The second
installs one room at a time.

**If the second pass is interrupted, do NOT start the server.** Users would
see part of a room as its members. Run the same command again.

## 7. Review the report

| Exit status | Meaning |
| --- | --- |
| 0 | Every archived room is in the target. |
| 2 | The run completed, but some archived room was not installed. |
| 1 | The run stopped. Keep the server stopped; fix the cause and run again. |

| Outcome | Meaning |
| --- | --- |
| `installed` | This run completed the room. |
| `already_applied` | An earlier run completed it. |
| `needs_coalescing` | The target already has the room. It is unchanged; coalescing does not exist. |
| `conflict` | Not installed, for the reason in the report. |
| `not_archived` | The bundle has another class for the room. |
| `pending` | The run stopped before the room was complete. Do not start the server. |

A completed run also prints `local users without an account=... deactivated=...`,
and the report names them for each room (`missing_users` and
`deactivated_users`). These users do not stop a room from being installed, and
`apply` does not create or reactivate an account. Read both before going on.

Explain every `conflict` before going on. A room left unfinished and then
changed by a running server is also a `conflict`; recovering it means a
[roll back](#roll-back) and applying again, which discards later writes.

## 8. Start the server and check

Confirm the #1312 precondition again, start the server, and repeat the client
history check from step 4 as a departed user. If it fails, stop the server and
[roll back](#roll-back).

No invite is restored, and no account, device, key or account data changes.
