use super::*;

#[cfg(unix)]
#[test]
fn grep_logs_per_invocation_cache_counts_through_common_formatter() {
    use ragfs::core::plugin::ServicePlugin;
    use ragfs::core::types::{ConfigValue, GrepOptions, PluginConfig};
    use ragfs::plugins::localfs::LocalFSPlugin;

    let root = std::env::temp_dir().join(format!("ragfs-grep-log-{}", uuid::Uuid::new_v4()));
    let data = root.join("data");
    fs::create_dir_all(&data).unwrap();
    let body = b"body\n";
    fs::write(data.join("file.txt"), body).unwrap();
    let log_path = root.join("capture.log");
    let writer = SharedFileWriter {
        file: Arc::new(Mutex::new(fs::File::create(&log_path).unwrap())),
    };
    let subscriber = tracing_subscriber::fmt()
        .with_max_level(Level::INFO)
        .event_format(CommonLogFormat)
        .with_writer(move || writer.clone())
        .finish();
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap();
    tracing::subscriber::with_default(subscriber, || {
        runtime.block_on(async {
            let options = GrepOptions {
                recursive: true,
                ..Default::default()
            };
            for (ttl_seconds, searches) in [(180, 2), (0, 1)] {
                let params = HashMap::from([
                    (
                        "local_dir".into(),
                        ConfigValue::String(data.display().to_string()),
                    ),
                    ("parallel_grep".into(), ConfigValue::Bool(true)),
                    ("grep_respect_ignore_files".into(), ConfigValue::Bool(false)),
                    (
                        "nas_cache".into(),
                        ConfigValue::Json(serde_json::json!({
                            "content": {"ttl_seconds": ttl_seconds},
                            "dir": {"ttl_seconds": ttl_seconds},
                        })),
                    ),
                ]);
                let fs = LocalFSPlugin::new()
                    .initialize(PluginConfig::single_backend("localfs", "/local", params))
                    .await
                    .unwrap();
                for _ in 0..searches {
                    assert_eq!(fs.grep("/", "body", options).await.unwrap().count, 1);
                }
            }
        })
    });
    let content = fs::read_to_string(&log_path).unwrap();
    fs::remove_dir_all(root).unwrap();
    let summaries: Vec<HashMap<_, _>> = content
        .lines()
        .filter_map(|line| line.split_once("message=\"nas cache summary\" "))
        .map(|(_, fields)| {
            fields
                .split_whitespace()
                .map(|field| {
                    let (key, value) = field.split_once('=').unwrap();
                    (key, value.trim_matches('"'))
                })
                .collect()
        })
        .collect();
    assert_eq!(summaries.len(), 6);

    let mut cache_ids = HashMap::new();
    let expected = [
        ("active", "0", "1"),
        ("active", "1", "0"),
        ("disabled", "0", "0"),
    ];
    for kind in ["content", "dir"] {
        let logs: Vec<_> = summaries
            .iter()
            .filter(|fields| fields["cache_type"] == kind)
            .collect();
        assert_eq!(logs.len(), expected.len(), "{kind}");
        for (fields, (status, hits, misses)) in logs.into_iter().zip(expected) {
            assert_eq!(fields["cache_status"], status);
            assert_eq!(fields["cache_hits"], hits);
            assert_eq!(fields["cache_misses"], misses);
            assert!(!fields.contains_key("grep_id"));
            assert!(!fields.contains_key("cache_enabled"));
            assert!(!fields.contains_key("cache_hit_rate"));

            let cache_id = fields["cache_id"];
            let bytes = fields["cache_bytes"].parse::<usize>().unwrap();
            if status == "disabled" {
                assert_eq!(cache_id, "-");
                assert_eq!(fields["cache_entries"], "0");
                assert_eq!(bytes, 0);
            } else {
                let id = uuid::Uuid::parse_str(cache_id).unwrap();
                assert_eq!(id, *cache_ids.entry(kind).or_insert(id));
                assert_eq!(fields["cache_entries"], "1");
                if kind == "content" {
                    assert_eq!(bytes, body.len());
                } else {
                    assert!(bytes > 0);
                }
            }
        }
    }
    assert_ne!(cache_ids["content"], cache_ids["dir"]);
}

#[test]
fn logging_timestamp_uses_utc_milliseconds() {
    assert_eq!(
        log_timestamp(UNIX_EPOCH + std::time::Duration::from_millis(12)),
        "1970-01-01T00:00:00.012Z"
    );
}

#[test]
fn logging_output_is_single_line_and_omits_unknown_fields() {
    let path = std::env::temp_dir().join(format!("ragfs-log-{}.txt", uuid::Uuid::new_v4()));
    let writer = SharedFileWriter {
        file: Arc::new(Mutex::new(
            OpenOptions::new()
                .create(true)
                .append(true)
                .open(&path)
                .unwrap(),
        )),
    };
    let subscriber = tracing_subscriber::fmt()
        .with_max_level(Level::TRACE)
        .event_format(CommonLogFormat)
        .with_writer(move || writer.clone())
        .finish();
    tracing::subscriber::with_default(subscriber, || {
        tracing::warn!(target: "ragfs.logging.test", total = 2u64, peer_id = "private-peer", "line1\nline2");
        tracing::debug!(target: "ragfs.logging.test", "debug event");
        tracing::info!(target: "ragfs.logging.test", "info event");
        tracing::error!(target: "ragfs.logging.test", "error event");
        tracing::trace!(target: "ragfs.logging.test", "trace event");
        tracing::warn!(target: "ragfs.logging.test", "{}", "x".repeat(3000));
    });
    let content = std::fs::read_to_string(&path).unwrap();
    std::fs::remove_file(path).unwrap();
    assert_eq!(content.lines().count(), 6);
    assert!(content.contains(" WARNING ragfs.logging.test pid="));
    assert!(content.contains("request_id=- trace_id=-"));
    assert!(content.contains("message=\"line1\\nline2\" total=2"));
    assert!(!content.contains("private-peer"));
    assert!(!content.contains('\u{1b}'));
    assert_eq!(content.matches(" DEBUG ragfs.logging.test").count(), 2);
    assert_eq!(content.matches(" INFO ragfs.logging.test").count(), 1);
    assert_eq!(content.matches(" ERROR ragfs.logging.test").count(), 1);
    assert!(content.contains("original_length=3000 truncated=true"));
}

#[test]
fn parse_tracing_level_accepts_critical_as_error() {
    assert_eq!(parse_tracing_level("CRITICAL").unwrap(), Level::ERROR);
}

#[test]
fn replace_tracing_log_file_switches_shared_writer_to_new_active_file() {
    let active = std::env::temp_dir().join(format!(
        "openviking-rust-tracing-active-{}.log",
        std::process::id()
    ));
    let rotated = std::env::temp_dir().join(format!(
        "openviking-rust-tracing-rotated-{}.log",
        std::process::id()
    ));
    let _ = fs::remove_file(&active);
    let _ = fs::remove_file(&rotated);

    let shared = Arc::new(Mutex::new(open_tracing_log_file(&active).unwrap()));
    let mut writer = SharedFileWriter {
        file: shared.clone(),
    };
    writer.write_all(b"before-rotate\n").unwrap();
    writer.flush().unwrap();

    fs::rename(&active, &rotated).unwrap();
    replace_tracing_log_file(&shared, &active).unwrap();

    writer.write_all(b"after-rotate\n").unwrap();
    writer.flush().unwrap();

    assert!(fs::read_to_string(&rotated)
        .unwrap()
        .contains("before-rotate"));
    assert!(fs::read_to_string(&active)
        .unwrap()
        .contains("after-rotate"));

    let _ = fs::remove_file(&active);
    let _ = fs::remove_file(&rotated);
}
