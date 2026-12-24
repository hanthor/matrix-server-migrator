//! Read-only selection of departed rooms for a later room-only recovery.
//!
//! Lists every source room without a joined local member and says what a
//! recovery may do with it, following `docs/departed-room-recovery-design.md`.
//! It never reads event bodies and never opens a target store.

use std::collections::BTreeMap;

use anyhow::Result;
use serde::{Deserialize, Serialize};
use tokio_postgres::{Client, IsolationLevel, Transaction};

use crate::SynapseSource;

/// What the source evidence allows a recovery to do with a room.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RecoveryClass {
    /// Has a timeline and a local departure with resolvable state: a
    /// candidate for installation if the target does not hold the room.
    Archived,
    /// Local users were only invited: evidence, not an actionable invite.
    PendingInvite,
    /// Departed, but the source holds no timeline: keep the PDUs only.
    CustodyOnly,
    /// The evidence is absent or contradictory; a person must decide.
    NeedsReview,
}

/// A local user's latest membership, as Synapse recorded it.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct LocalMembership {
    pub user_id: String,
    pub membership: String,
    pub event_id: String,
    pub forgotten: bool,
    /// The membership event is accepted, is not an outlier and has a state
    /// group, so room state at that point can be rebuilt.
    pub has_state: bool,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct RecoveryRoom {
    pub room_id: String,
    pub version: String,
    pub class: RecoveryClass,
    /// All stored events, including outliers and rejected events.
    pub source_events: u64,
    /// Accepted events that are not outliers.
    pub timeline_events: u64,
    pub local_memberships: Vec<LocalMembership>,
}

/// Names private rooms and users: handle it as private evidence.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct RecoveryScope {
    pub server_name: String,
    pub class_counts: BTreeMap<RecoveryClass, usize>,
    pub source_events: u64,
    pub rooms: Vec<RecoveryRoom>,
}

fn classify(timeline_events: u64, memberships: &[LocalMembership]) -> RecoveryClass {
    let departed = |m: &LocalMembership| matches!(m.membership.as_str(), "leave" | "ban");
    if memberships.is_empty()
        || memberships
            .iter()
            .any(|m| !departed(m) && m.membership != "invite")
    {
        return RecoveryClass::NeedsReview;
    }
    if !memberships.iter().any(departed) {
        return RecoveryClass::PendingInvite;
    }
    if timeline_events == 0 {
        return RecoveryClass::CustodyOnly;
    }
    if memberships.iter().any(|m| departed(m) && m.has_state) {
        RecoveryClass::Archived
    } else {
        RecoveryClass::NeedsReview
    }
}

const ROOMS_SQL: &str = "
WITH event_counts AS (
  SELECT room_id, count(*) AS source_events,
         count(*) FILTER (WHERE NOT outlier AND rejection_reason IS NULL) AS timeline_events
    FROM events GROUP BY room_id
), joined AS (
  SELECT DISTINCT state.room_id
    FROM current_state_events AS state
    INNER JOIN room_memberships AS member ON member.event_id = state.event_id
   WHERE state.type = 'm.room.member'
     AND right(state.state_key, length($1) + 1) = ':' || $1
     AND member.membership = 'join'
)
SELECT room.room_id, COALESCE(room.room_version, '1'),
       COALESCE(event_counts.source_events, 0),
       COALESCE(event_counts.timeline_events, 0),
       joined.room_id IS NOT NULL
  FROM rooms AS room
  LEFT JOIN event_counts ON event_counts.room_id = room.room_id
  LEFT JOIN joined ON joined.room_id = room.room_id
 ORDER BY room.room_id";

const MEMBERSHIPS_SQL: &str = "
SELECT latest.room_id, latest.user_id, latest.membership, latest.event_id,
       COALESCE(member.forgotten, 0) <> 0,
       COALESCE(NOT event.outlier AND event.rejection_reason IS NULL, false)
         AND EXISTS (SELECT 1 FROM event_to_state_groups AS state
                      WHERE state.event_id = latest.event_id)
  FROM local_current_membership AS latest
  LEFT JOIN room_memberships AS member ON member.event_id = latest.event_id
  LEFT JOIN events AS event ON event.event_id = latest.event_id
 WHERE right(latest.user_id, length($1) + 1) = ':' || $1
 ORDER BY latest.room_id, latest.user_id";

/// Which database a scope was read from.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct SourceIdentity {
    /// Identifies the PostgreSQL cluster, so a restored copy has its own.
    pub(crate) system_identifier: String,
    /// `None` when the source holds no events.
    pub(crate) max_stream_ordering: Option<i64>,
}

const IDENTITY_SQL: &str = "
SELECT (SELECT system_identifier::text FROM pg_control_system()),
       (SELECT max(stream_ordering) FROM events)";

async fn read_only_snapshot(client: &mut Client) -> Result<Transaction<'_>> {
    Ok(client
        .build_transaction()
        .read_only(true)
        .isolation_level(IsolationLevel::RepeatableRead)
        .start()
        .await?)
}

impl SynapseSource {
    /// Classify every room that joined-only selection leaves behind, from one
    /// read-only snapshot.
    pub async fn recovery_scope(&self) -> Result<RecoveryScope> {
        let mut client = self.connect().await?;
        let snapshot = read_only_snapshot(&mut client).await?;
        self.read_scope(&snapshot).await
    }

    /// The same scope, with the identity of the database in the same snapshot.
    pub(crate) async fn identified_recovery_scope(
        &self,
    ) -> Result<(RecoveryScope, SourceIdentity)> {
        let mut client = self.connect().await?;
        let snapshot = read_only_snapshot(&mut client).await?;
        let row = snapshot.query_one(IDENTITY_SQL, &[]).await?;
        let identity = SourceIdentity {
            system_identifier: row.get(0),
            max_stream_ordering: row.get(1),
        };
        Ok((self.read_scope(&snapshot).await?, identity))
    }

    async fn read_scope(&self, snapshot: &Transaction<'_>) -> Result<RecoveryScope> {
        let mut memberships: BTreeMap<String, Vec<LocalMembership>> = BTreeMap::new();
        for row in snapshot
            .query(MEMBERSHIPS_SQL, &[&self.server_name])
            .await?
        {
            memberships
                .entry(row.get(0))
                .or_default()
                .push(LocalMembership {
                    user_id: row.get(1),
                    membership: row.get(2),
                    event_id: row.get(3),
                    forgotten: row.get(4),
                    has_state: row.get(5),
                });
        }
        let mut scope = RecoveryScope {
            server_name: self.server_name.clone(),
            class_counts: BTreeMap::new(),
            source_events: 0,
            rooms: Vec::new(),
        };
        for row in snapshot.query(ROOMS_SQL, &[&self.server_name]).await? {
            let room_id: String = row.get(0);
            let local_memberships = memberships.remove(&room_id).unwrap_or_default();
            if row.get(4) {
                continue;
            }
            let source_events = row.get::<_, i64>(2) as u64;
            let timeline_events = row.get::<_, i64>(3) as u64;
            let class = classify(timeline_events, &local_memberships);
            *scope.class_counts.entry(class).or_default() += 1;
            scope.source_events += source_events;
            scope.rooms.push(RecoveryRoom {
                room_id,
                version: row.get(1),
                class,
                source_events,
                timeline_events,
                local_memberships,
            });
        }
        anyhow::ensure!(
            memberships.is_empty(),
            "{} rooms have a local membership but no row in the source rooms table",
            memberships.len()
        );
        Ok(scope)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn member(membership: &str, has_state: bool) -> LocalMembership {
        LocalMembership {
            user_id: "@a:example.org".to_owned(),
            membership: membership.to_owned(),
            event_id: "$event".to_owned(),
            forgotten: false,
            has_state,
        }
    }

    #[test]
    fn departed_rooms_are_classified_from_source_evidence() {
        use RecoveryClass::*;
        let cases: &[(u64, &[LocalMembership], RecoveryClass)] = &[
            (9, &[member("leave", true)], Archived),
            (9, &[member("ban", true)], Archived),
            // One resolvable departure is enough, whatever else is recorded.
            (
                9,
                &[member("leave", false), member("leave", true)],
                Archived,
            ),
            (
                9,
                &[member("invite", false), member("leave", true)],
                Archived,
            ),
            (0, &[member("invite", false)], PendingInvite),
            (9, &[member("invite", true)], PendingInvite),
            (0, &[member("leave", false)], CustodyOnly),
            (
                0,
                &[member("invite", false), member("ban", false)],
                CustodyOnly,
            ),
            // A timeline without a resolvable departure has no safe cutoff.
            (9, &[member("leave", false)], NeedsReview),
            // Latest join contradicts a current state without local joins.
            (
                9,
                &[member("join", true), member("leave", true)],
                NeedsReview,
            ),
            (9, &[member("knock", true)], NeedsReview),
            (9, &[], NeedsReview),
        ];
        for (timeline, memberships, expected) in cases {
            assert_eq!(
                classify(*timeline, memberships),
                *expected,
                "{timeline} timeline events, {memberships:?}"
            );
        }
    }

    /// Runs both queries on a real PostgreSQL. The fixture creates Synapse
    /// tables and leaves them there, so use a new, empty database each time.
    #[tokio::test]
    #[ignore = "needs MIGRATOR_TEST_PG_CONN pointing at a disposable, empty database"]
    async fn scope_reads_every_room_without_a_local_join() {
        let conn = std::env::var("MIGRATOR_TEST_PG_CONN").unwrap();
        let source = SynapseSource::new(conn, "example.org".to_owned(), String::new());
        let client = source.connect().await.unwrap();
        // CREATE TABLE fails if the database already holds a Synapse schema.
        client
            .batch_execute(include_str!("../tests/recovery_scope.sql"))
            .await
            .unwrap();

        let scope = source.recovery_scope().await.unwrap();
        let rooms: Vec<_> = scope
            .rooms
            .iter()
            .map(|r| {
                (
                    r.room_id.as_str(),
                    r.version.as_str(),
                    r.class,
                    r.source_events,
                    r.timeline_events,
                )
            })
            .collect();
        use RecoveryClass::*;
        assert_eq!(
            rooms,
            [
                ("!archived", "11", Archived, 4, 2),
                ("!invited", "1", PendingInvite, 1, 0),
                ("!nobody", "10", NeedsReview, 0, 0),
                ("!outlier", "10", CustodyOnly, 1, 0),
                ("!rejected", "10", NeedsReview, 2, 1),
            ]
        );
        assert_eq!(scope.source_events, 8);
        let archived = &scope.rooms[0].local_memberships;
        assert_eq!(archived.len(), 1, "remote users are not local memberships");
        assert_eq!(archived[0].user_id, "@a:example.org");
        assert!(archived[0].forgotten && archived[0].has_state);
        let json = serde_json::to_value(&scope).unwrap();
        assert_eq!(json["class_counts"]["needs_review"], 2);

        let (identified, identity) = source.identified_recovery_scope().await.unwrap();
        assert_eq!(serde_json::to_value(&identified).unwrap(), json);
        assert_eq!(identity.max_stream_ordering, Some(42));
        let control: String = client
            .query_one(
                "SELECT system_identifier::text FROM pg_control_system()",
                &[],
            )
            .await
            .unwrap()
            .get(0);
        assert_eq!(identity.system_identifier, control);

        let directory =
            std::env::temp_dir().join(format!("migrator-handoff-pg-{}", std::process::id()));
        let error = source.recovery_handoff(&directory, 41).await.unwrap_err();
        assert!(error.to_string().contains("not the frozen source"));
        assert!(!directory.exists());
        let counts = source.recovery_handoff(&directory, 42).await.unwrap();
        assert_eq!(counts, scope.class_counts);
        let manifest: serde_json::Value =
            serde_json::from_slice(&std::fs::read(directory.join("source.json")).unwrap()).unwrap();
        assert_eq!(manifest["system_identifier"], control);
        assert_eq!(manifest["max_stream_ordering"], 42);
        std::fs::remove_dir_all(&directory).unwrap();

        client
            .execute(
                "INSERT INTO local_current_membership VALUES ('!orphan', '@a:example.org', '$o', 'leave')",
                &[],
            )
            .await
            .unwrap();
        let error = source.recovery_scope().await.unwrap_err().to_string();
        assert!(error.starts_with("1 rooms have a local membership"));
        assert!(!error.contains("!orphan"));
    }
}
