use std::process::Command;

/// The high-water mark is what ties the handoff to the frozen capture, so
/// nothing may be read or written without it.
#[test]
fn handoff_requires_an_integer_high_water_mark() {
    let path = std::env::temp_dir().join(format!("migrator-cli-handoff-{}", std::process::id()));
    for value in [None, Some(""), Some("private"), Some("4.5")] {
        let mut command = Command::new(env!("CARGO_BIN_EXE_migrator-cli"));
        command
            .arg("recovery-handoff")
            .arg(&path)
            .env_remove("MIGRATOR_PLAN")
            // Refused later, so a skipped check cannot reach a database.
            .env("MIGRATOR_PG_CONN", "host=private password=private")
            .env_remove("MIGRATOR_EXPECTED_STREAM_HIGH_WATER");
        if let Some(value) = value {
            command.env("MIGRATOR_EXPECTED_STREAM_HIGH_WATER", value);
        }
        let output = command.output().unwrap();
        let stderr = String::from_utf8(output.stderr).unwrap();
        assert!(!output.status.success());
        assert!(
            stderr.contains("set MIGRATOR_EXPECTED_STREAM_HIGH_WATER"),
            "{stderr}"
        );
        assert!(!stderr.contains("private"));
        assert!(!path.exists());
    }
}
