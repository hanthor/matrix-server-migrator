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
- new private paths for the handoff, bundle, reports and backup

Use one Spindle build for `plan`, `apply` and the server started afterwards:

- It needs the `synapse-import` feature. Release builds have it.
- It **must include [tuna-os/spindle#1312](https://github.com/tuna-os/spindle/pull/1312)**,
  which keeps recovered history from being sent to push and application
  services. Check the revision of the build that is actually deployed; do not
  assume it. If it is older, upgrade first.

The handoff, bundle and reports name rooms and users. Keep them private.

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

The server can stay running. Set `SPINDLE_SYNAPSE_SIGNING_KEY_FILE` to the
Synapse signing key file to have this server's signatures checked.

```sh
spindle recover-synapse-rooms plan /private/recovery-handoff/source.json \
  --rooms /private/recovery-handoff/rooms.txt --output /private/recovery-bundle
```

Exit status 0 means no room needs review. 2 means the bundle is complete but a
room needs review: read why before going on. 1 means there is no bundle.

## 4. Rehearse on a disposable copy

Make a copy of the post-cutover target from a backup. Isolate it: no
federation, push or application-service delivery, and no production clients.
With its server stopped, run:

```sh
spindle recover-synapse-rooms apply REHEARSAL_CONFIG /private/recovery-bundle \
  --source /private/recovery-handoff/source.json \
  --checkpoint /private/rehearsal-report.json
```

Then:

1. Test a repeat. Either interrupt the second pass and run the same command
   again until it completes, or run it a second time after it completes: the
   installed rooms must report `already_applied`.
2. Review the report, as in step 7.
3. Start the copy. Sign in as a departed user and check a recovered room that
   they have not forgotten, ideally one where others kept talking: history
   must be readable up to their departure, with nothing after it.

The rehearsal passes only if all of this does.

## 5. Stop the runtime and back up the real target

Stop the server first. `apply` refuses to run beside it, and `spindle backup`
needs the store to itself. A backup taken now also holds every accepted write.

```sh
spindle backup TARGET_CONFIG /private/pre-recovery.backup
```

**An applied room cannot be removed.** This backup is the only way back.
Verify it before going on: `spindle restore CONFIG FILE` with a config that
points at a new, empty store must succeed. Keep a copy off the host.

## 6. Apply

With the server still stopped:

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

Explain every `conflict` before going on. A room left unfinished and then
changed by a running server is also a `conflict`; recovering it means restoring
the step 5 backup and applying again, which discards later writes.

## 8. Start the server and check

Confirm the #1312 precondition again, start the server, and repeat the client
history check from step 4 as a departed user.

No invite is restored, and no account, device, key or account data changes.
