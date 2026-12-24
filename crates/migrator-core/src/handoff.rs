//! Input files for Spindle's read-only planner, `spindle
//! recover-synapse-rooms plan`, written from the verified frozen source.

use std::collections::BTreeMap;
use std::io::Write;
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::Path;

use anyhow::{Context, Result};
use serde::Serialize;

use crate::recovery::SourceIdentity;
use crate::synapse::reject_inline_password;
use crate::{RecoveryClass, RecoveryScope, SynapseSource};

/// Spindle's source manifest. It rejects unknown fields.
#[derive(Serialize)]
struct SourceManifest<'a> {
    format_version: u32,
    server_name: &'a str,
    postgres: &'a str,
    system_identifier: &'a str,
    max_stream_ordering: i64,
}

/// The finished content of every file, so that all checks precede any write.
#[derive(Debug)]
struct Handoff {
    scope: String,
    rooms: String,
    source: String,
}

impl Handoff {
    fn new(
        scope: &RecoveryScope,
        identity: &SourceIdentity,
        conn: &str,
        expected_high_water: i64,
    ) -> Result<Self> {
        reject_inline_password(conn)?;
        anyhow::ensure!(
            identity.max_stream_ordering == Some(expected_high_water),
            "the database is not the frozen source: its highest stream ordering \
             differs from MIGRATOR_EXPECTED_STREAM_HIGH_WATER"
        );
        let manifest = SourceManifest {
            format_version: 1,
            server_name: &scope.server_name,
            postgres: conn,
            system_identifier: &identity.system_identifier,
            max_stream_ordering: expected_high_water,
        };
        Ok(Self {
            scope: serde_json::to_string_pretty(scope)? + "\n",
            rooms: rooms_file(scope)?,
            source: serde_json::to_string_pretty(&manifest)? + "\n",
        })
    }

    fn write(&self, directory: &Path) -> Result<()> {
        // Fails if the path exists in any form, including a dangling symlink.
        std::fs::DirBuilder::new()
            .mode(0o700)
            .create(directory)
            .context("cannot create the handoff directory; it must be a new path")?;
        for (name, content) in [
            ("scope.json", &self.scope),
            ("rooms.txt", &self.rooms),
            ("source.json", &self.source),
        ] {
            std::fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(directory.join(name))
                .and_then(|mut file| file.write_all(content.as_bytes()))
                .with_context(|| {
                    format!("cannot write {name}; delete the incomplete handoff directory")
                })?;
        }
        Ok(())
    }
}

/// One room ID per line, for rooms of every class: Spindle classifies again.
fn rooms_file(scope: &RecoveryScope) -> Result<String> {
    anyhow::ensure!(!scope.rooms.is_empty(), "the source has no departed rooms");
    let invalid = scope
        .rooms
        .iter()
        .filter(|r| !r.room_id.starts_with('!') || r.room_id.contains(char::is_whitespace))
        .count();
    anyhow::ensure!(
        invalid == 0,
        "{invalid} room IDs do not start with '!' or contain whitespace; \
         Spindle's planner would reject the list"
    );
    Ok(scope
        .rooms
        .iter()
        .map(|r| format!("{}\n", r.room_id))
        .collect())
}

impl SynapseSource {
    /// Write `scope.json`, `rooms.txt` and `source.json` to a new private
    /// directory, from one read-only snapshot. Nothing is written unless the
    /// database matches the frozen capture's high-water mark.
    pub async fn recovery_handoff(
        &self,
        directory: &Path,
        expected_high_water: i64,
    ) -> Result<BTreeMap<RecoveryClass, usize>> {
        reject_inline_password(&self.conn)?;
        let (scope, identity) = self.identified_recovery_scope().await?;
        Handoff::new(&scope, &identity, &self.conn, expected_high_water)?.write(directory)?;
        Ok(scope.class_counts)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::RecoveryRoom;
    use std::os::unix::fs::PermissionsExt;

    const CONN: &str = "host=private-db user=reader dbname=synapse";

    fn scope(rooms: &[(&str, RecoveryClass)]) -> RecoveryScope {
        let mut scope = RecoveryScope {
            server_name: "example.org".to_owned(),
            class_counts: BTreeMap::new(),
            source_events: 0,
            rooms: Vec::new(),
        };
        for (room_id, class) in rooms {
            *scope.class_counts.entry(*class).or_default() += 1;
            scope.rooms.push(RecoveryRoom {
                room_id: (*room_id).to_owned(),
                version: "11".to_owned(),
                class: *class,
                source_events: 0,
                timeline_events: 0,
                local_memberships: Vec::new(),
            });
        }
        scope
    }

    fn every_class() -> RecoveryScope {
        scope(&[
            ("!a:example.org", RecoveryClass::Archived),
            ("!b:example.org", RecoveryClass::PendingInvite),
            ("!c:example.org", RecoveryClass::CustodyOnly),
            ("!d", RecoveryClass::NeedsReview),
        ])
    }

    fn identity(max_stream_ordering: Option<i64>) -> SourceIdentity {
        SourceIdentity {
            system_identifier: "7412345678901234567".to_owned(),
            max_stream_ordering,
        }
    }

    fn new_path(name: &str) -> std::path::PathBuf {
        let path =
            std::env::temp_dir().join(format!("migrator-handoff-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&path);
        path
    }

    #[test]
    fn rooms_file_lists_every_class_and_refuses_what_spindle_rejects() {
        assert_eq!(
            rooms_file(&every_class()).unwrap(),
            "!a:example.org\n!b:example.org\n!c:example.org\n!d\n"
        );
        let error = rooms_file(&scope(&[])).unwrap_err().to_string();
        assert!(error.contains("no departed rooms"));
        for id in ["#secret", "secret", "", "!sec ret", "!secret\n!other"] {
            let error = rooms_file(&scope(&[
                ("!ok", RecoveryClass::Archived),
                (id, RecoveryClass::Archived),
            ]))
            .unwrap_err()
            .to_string();
            assert!(error.starts_with("1 room IDs"));
            assert!(!error.contains("sec") && !error.contains("!ok"));
        }
    }

    #[test]
    fn manifest_has_exactly_the_fields_spindle_accepts() {
        let handoff = Handoff::new(&every_class(), &identity(Some(42)), CONN, 42).unwrap();
        assert_eq!(
            serde_json::from_str::<serde_json::Value>(&handoff.source).unwrap(),
            serde_json::json!({
                "format_version": 1,
                "server_name": "example.org",
                "postgres": CONN,
                "system_identifier": "7412345678901234567",
                "max_stream_ordering": 42,
            })
        );
    }

    #[test]
    fn another_database_is_refused_without_naming_it() {
        for actual in [Some(41), Some(43), None] {
            let error = Handoff::new(&every_class(), &identity(actual), CONN, 42)
                .unwrap_err()
                .to_string();
            assert!(error.contains("not the frozen source"));
            assert!(!error.contains("private-db") && !error.contains("!a"));
        }
    }

    #[tokio::test]
    async fn inline_password_is_refused_before_connecting_or_writing() {
        let conn = "host=private-db password=private-secret";
        let path = new_path("password");
        let source = SynapseSource::new(conn.to_owned(), "example.org".to_owned(), String::new());
        for error in [
            source.recovery_handoff(&path, 42).await.unwrap_err(),
            Handoff::new(&every_class(), &identity(Some(42)), conn, 42).unwrap_err(),
        ] {
            let error = format!("{error:?}");
            assert!(error.contains("SPINDLE_SYNAPSE_PASSWORD"));
            assert!(!error.contains("private"));
        }
        assert!(!path.exists());
    }

    #[test]
    fn files_are_private_and_an_existing_path_is_left_alone() {
        let path = new_path("files");
        let scope = every_class();
        let handoff = Handoff::new(&scope, &identity(Some(42)), CONN, 42).unwrap();
        handoff.write(&path).unwrap();
        let mode = |p: &Path| std::fs::metadata(p).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode(&path), 0o700);
        let mut names = Vec::new();
        for entry in std::fs::read_dir(&path).unwrap() {
            let entry = entry.unwrap();
            assert_eq!(mode(&entry.path()), 0o600);
            names.push(entry.file_name().into_string().unwrap());
        }
        names.sort();
        assert_eq!(names, ["rooms.txt", "scope.json", "source.json"]);
        assert_eq!(
            std::fs::read_to_string(path.join("scope.json")).unwrap(),
            serde_json::to_string_pretty(&scope).unwrap() + "\n"
        );
        std::fs::remove_dir_all(&path).unwrap();

        // Even an empty directory is refused, and stays empty.
        std::fs::create_dir(&path).unwrap();
        let error = handoff.write(&path).unwrap_err().to_string();
        assert!(error.contains("must be a new path"));
        assert_eq!(std::fs::read_dir(&path).unwrap().count(), 0);
        std::fs::remove_dir(&path).unwrap();
    }
}
