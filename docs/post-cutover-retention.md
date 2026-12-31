# Post-cutover retention and cleanup

What to keep after reilly.asia moved to Spindle, for how long, and what to
retire afterwards. This is a decision record: nothing in the cluster was
inspected or changed to write it. Every command below is read-only.

## Decision

**N = 30 days**, counted from when Spindle first accepted a client or
federation write. [The cutover](cutover-reilly-asia.md) records that moment in
its private evidence.

- Production moved on 2026-10-08, so the window ends on **2026-11-07**. If the
  private record gives a later time, count from that.
- The end of the window permits retirement. It does not trigger it: an operator
  still runs the checks below and removes each item by hand.
- 30 days leaves time for problems that show up late, such as a device that
  rarely signs in. Extending it costs only disk space; deletion cannot be undone.

Keeping Synapse does not make rollback simple. Spindle has accepted writes, so
new events must be reconciled first. See the
[rollback boundary](cutover-reilly-asia.md#rollback-boundary).

## Keep

| Item | Keep until |
| --- | --- |
| StatefulSets `ess-synapse-main`, `ess-synapse-fed-sender`, `ess-synapse-sliding-sync` in `ess`, at 0 replicas and **not deleted** | At least N. After that, for as long as the ESS chart renders them: the Helm overlay refuses a render without them. |
| Database `synapse` on `postgres/deployment/postgres` | N, and until the holds below are cleared |
| Database `mas` on the same server | **As long as MAS runs.** Spindle delegates login to it, so this is a live database, not a leftover. The [MAS plan](plans/mas-to-spindle-oidc.md) covers its retirement. |
| Source media PVC `ess/synapse-media-preseed` | Same as database `synapse` |
| S3 captures under `postgres/spindle-cutover/`: source, control and cold target | N, and until the holds below are cleared. Delete these last. |

Never part of this cleanup: `ess-spindle` and its PVC `ess-spindle-data`,
HAProxy, MAS, the `postgres` deployment, and the Secrets in `ess`.

### Holds that outlast N

Keep the `synapse` database, the source media and the S3 captures while either
of these is open, even after N:

- **Departed rooms.** The import carried joined rooms only. Departed history
  and pending invitations exist only in the source and its backups. Both
  `plan` and `apply` read a restored copy of the source. Wait until the
  [recovery](departed-room-recovery-runbook.md) is finished or dropped, even
  though the 30-day window has ended.
- **Other data left behind.** Decide whether anything in
  [import skips](import-skips.md) or [remote media](remote-media.md) is still
  wanted; the Synapse copy may be the only one.

Before dropping the `synapse` database, confirm that the S3 source capture is
complete and has passed an [independent restore](source-restore.md). It is then
the only copy.

The existing PostgreSQL backup CronJob removes older backups, and the bucket's
lifecycle policy could not be read. Check that the captures are still there
instead of assuming it.

## Check the kept state

```sh
k=(kubectl --kubeconfig /home/ubuntu/.kube/config-aws-migration --context admin@aws-migration)
# All three must show 0 replicas.
"${k[@]}" -n ess get statefulset ess-synapse-main ess-synapse-fed-sender ess-synapse-sliding-sync
"${k[@]}" -n ess get pvc synapse-media-preseed
# Both databases must be listed.
"${k[@]}" -n postgres exec deploy/postgres -- psql -X -U postgres -Atc \
  "SELECT datname, pg_size_pretty(pg_database_size(datname)) FROM pg_database WHERE datname IN ('synapse','mas')"
# Needs read access to the backup bucket. Look for CAPTURE-COMPLETE.
aws s3 ls --region eu-north-1 --recursive "s3://$BUCKET/postgres/spindle-cutover/"
```

## Retire after N

Work from top to bottom. The commands use `k` from above. Record each
resource's UID first and delete by exact name, never by a broad label. The
PVCs use `local-path` storage, so deleting one is expected to delete its data.

| Item | Resources | Read-only check | Ready when |
| --- | --- | --- | --- |
| Maintenance deployment | In `ess`: Deployment and Service `ess-spindle-maintenance`, ConfigMap `ess-spindle-maintenance-v1` | `"${k[@]}" -n ess get deploy,svc,cm,ingress -o wide \| grep maintenance; "${k[@]}" -n ess get ingress -o yaml \| grep ess-spindle-maintenance` | The second command prints nothing: no ingress routes to it |
| Source-media exporter | Pod `ess/ess-spindle-source-media-export`. Not its PVC, `synapse-media-preseed` | `"${k[@]}" -n ess get pod ess-spindle-source-media-export` | No capture is running |
| Uploader pod | In `postgres`: Pods `spindle-cutover-stream-upload` and `-v2`, ConfigMaps `spindle-cutover-stream-script` and `-v2`. Not the Secret `postgres-backup-s3`, which the backups use | `"${k[@]}" -n postgres get pod,cm \| grep spindle-cutover-stream` | No upload is running |
| Cold restore PVCs | In `ess`: PVCs `ess-spindle-cold-restore` and `ess-spindle-cold-source-media`, Pods `ess-spindle-cold-restore` and `ess-spindle-cold-export` | `"${k[@]}" -n ess get pod,pvc -l spindle.tunaos.org/role=cold-target-proof` | The S3 cold target archive is present |
| node12 restore PG | In `spindle-rehearsal`: Pod, PVC and NetworkPolicy `source-backup-restore-pg16-node12` | `"${k[@]}" -n spindle-rehearsal get pod,pvc,networkpolicy source-backup-restore-pg16-node12` | The restore proof is saved and the [recovery](departed-room-recovery-runbook.md) (`plan` and `apply`) is finished or dropped, even after the 30-day window |
| Rehearsal namespace | Everything left in `spindle-rehearsal` | `"${k[@]}" -n spindle-rehearsal get all,pvc,cm,secret,networkpolicy` | Both conditions below are met |

Retire the rehearsal namespace last. It holds more than the rehearsal:

- [Staging Spindle](../ops/staging.yaml), which tests candidate binaries on
  real data. Move it or decide to drop it.
- The `synapse_dark` and `mas_dark` fixture databases, which the
  [MAS plan](plans/mas-to-spindle-oidc.md) uses for its tests. Finish that work
  or save the fixtures elsewhere.

## Helm desired state

The desired state of release `ess` must stay Spindle: the three Synapse writers
at 0 replicas and all three HAProxy pools pointing at `ess-spindle`. Values
alone do not express this. It needs the reviewed target chart, or
[`helm-post-render.py`](../scripts/production-cutover/helm-post-render.py) with
`--mode target`, on **every** install and upgrade; see
[Helm ownership](production-cutover.md#helm-ownership-and-persistent-desired-state).
The chart and values are private and not in this repository.

Never run `helm rollback` to revision 1. It starts Synapse and routes traffic
to it.

This check, run in Bash from the repository root with PyYAML installed, passes
when the target overlay would change nothing in the stored release. It does not
print the manifest, which may contain credentials:

```sh
render=scripts/production-cutover/helm-post-render.py
if manifest=$(helm --kubeconfig /home/ubuntu/.kube/config-aws-migration \
     --kube-context admin@aws-migration -n ess get manifest ess) &&
   now=$(python3 "$render" --mode source <<<"$manifest") &&
   want=$(python3 "$render" --mode target <<<"$manifest") &&
   [ "$now" = "$want" ]
then echo "Helm desired state is Spindle"
else echo "NOT CONFIRMED: do not upgrade ess"
fi
```
