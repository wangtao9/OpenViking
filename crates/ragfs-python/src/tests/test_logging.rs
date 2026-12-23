use super::*;

#[test]
fn grep_logs_per_invocation_cache_counts_through_common_formatter() {
    use ragfs::core::plugin::ServicePlugin;
    use ragfs::core::types::{ConfigValue, GrepContentCallback, GrepOptions, PluginConfig};
    use ragfs::plugins::localfs::LocalFSPlugin;

    let root = std::env::temp_dir().join(format!("ragfs-grep-log-{}", uuid::Uuid::new_v4()));
    std::fs::create_dir(&root).unwrap();
    let log_path = root.join("capture.log");
    let writer = SharedFileWriter {
        file: Arc::new(Mutex::new(
            OpenOptions::new()
                .create(true)
                .append(true)
                .open(&log_path)
                .unwrap(),
        )),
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
            let data = root.join("data");
            std::fs::create_dir(&data).unwrap();
            for i in 0..4 {
                std::fs::write(data.join(format!("file{i}")), "body\n").unwrap();
            }
            std::fs::write(data.join("large"), vec![b'x'; 8193]).unwrap();
            let params = HashMap::from([
                (
                    "local_dir".into(),
                    ConfigValue::String(data.display().to_string()),
                ),
                ("parallel_grep".into(), ConfigValue::Bool(true)),
                ("grep_respect_ignore_files".into(), ConfigValue::Bool(false)),
                ("nas_cache".into(), ConfigValue::Json(serde_json::json!({"content": {"ttl_seconds": 180}, "dir": {"ttl_seconds": 180}}))),
            ]);
            let fs = LocalFSPlugin::new()
                .initialize(PluginConfig::single_backend(
                    "localfs",
                    "/local",
                    params.clone(),
                ))
                .await
                .unwrap();
            let options = GrepOptions {
                recursive: true,
                ..Default::default()
            };
            fs.grep("/", "absent", options).await.unwrap();
            let (a, b) = tokio::join!(
                fs.grep("/", "body", options),
                fs.grep("/", "absent", options),
            );
            assert_eq!(a.unwrap().count, 4);
            assert_eq!(b.unwrap().count, 0);
            fs.grep(
                "/",
                "body",
                GrepOptions {
                    node_limit: Some(0),
                    ..options
                },
            )
            .await
            .unwrap();
            assert!(fs.grep("/", "[", options).await.is_err());
            let callbacks: [GrepContentCallback; 1] = [Arc::new(|_, bytes| Ok(bytes))];
            fs.grep(
                "/",
                "body",
                GrepOptions {
                    content_callbacks: &callbacks,
                    ..options
                },
            )
            .await
            .unwrap();
            let other = LocalFSPlugin::new()
                .initialize(PluginConfig::single_backend(
                    "localfs",
                    "/other",
                    params.clone(),
                ))
                .await
                .unwrap();
            other.grep("/", "absent", options).await.unwrap();
            let mut params = params;
            params.insert("nas_cache".into(), ConfigValue::Json(serde_json::json!({})));
            let disabled = LocalFSPlugin::new()
                .initialize(PluginConfig::single_backend("localfs", "/local", params))
                .await
                .unwrap();
            disabled.grep("/", "body", options).await.unwrap();
        })
    });
    let content = std::fs::read_to_string(&log_path).unwrap();
    std::fs::remove_dir_all(root).unwrap();
    let dir_logs = content
        .lines()
        .filter(|line| line.contains("nas cache summary") && line.contains("cache_type=\"dir\""))
        .collect::<Vec<_>>();
    assert_eq!(dir_logs.len(), 8);
    assert!(dir_logs[0].contains("cache_hits=0"));
    assert!(dir_logs[0].contains("cache_misses=1"));
    for log in &dir_logs[1..3] {
        assert!(log.contains("cache_hits=1"));
        assert!(log.contains("cache_misses=0"));
    }
    for log in &dir_logs[..7] {
        assert!(log.contains("cache_entries=1"));
        let bytes = log
            .split_whitespace()
            .find_map(|field| {
                field
                    .strip_prefix("cache_bytes=")
                    .and_then(|v| v.parse::<usize>().ok())
            })
            .unwrap();
        assert!(bytes >= 25);
    }
    let logs = content
        .lines()
        .filter(|line| {
            line.contains("nas cache summary") && line.contains("cache_type=\"content\"")
        })
        .collect::<Vec<_>>();
    assert_eq!(logs.len(), 8);
    assert!(logs[0].contains("cache_hits=0"));
    assert!(logs[0].contains("cache_misses=5"));
    assert!(logs[0].contains("cache_hit_rate=0.0"));
    for log in &logs[1..3] {
        assert!(log.contains("cache_hit_rate=0.8"));
        assert!(log.contains("cache_hits=4"));
        assert!(log.contains("cache_misses=1"));
    }
    assert!(logs[3].contains("cache_status=\"no_lookups\""));
    assert!(logs[4].contains("failed=true"));
    assert!(logs[5].contains("cache_status=\"bypassed\""));
    assert!(logs[6].contains("cache_hits=0"));
    assert!(logs[6].contains("cache_misses=5"));
    assert!(logs[7].contains("cache_enabled=false"));
    assert!(logs[7].contains("cache_status=\"disabled\""));
    for log in logs[3..6].iter().chain(&logs[7..]) {
        assert!(log.contains("cache_hits=0"));
        assert!(log.contains("cache_misses=0"));
        assert!(!log.contains("cache_hit_rate="));
    }
    let ids = logs
        .iter()
        .map(|line| {
            line.split_whitespace()
                .find(|field| field.starts_with("grep_id="))
                .unwrap()
        })
        .collect::<std::collections::HashSet<_>>();
    assert_eq!(ids.len(), 8);
    let cache_id = |line: &str| {
        line.split_whitespace()
            .find(|field| field.starts_with("cache_id="))
            .unwrap()
            .to_owned()
    };
    let first_id = cache_id(logs[0]);
    let parsed_id = first_id
        .strip_prefix("cache_id=\"")
        .unwrap()
        .trim_end_matches('"');
    uuid::Uuid::parse_str(parsed_id).unwrap();
    for log in &logs[..7] {
        assert!(log.contains("cache_entries=4"));
        assert!(log.contains("cache_bytes=20"));
    }
    for log in &logs[..6] {
        assert_eq!(cache_id(log), first_id);
    }
    assert_ne!(cache_id(logs[6]), first_id);
    assert!(logs[7].contains("cache_id=\"-\""));
    assert!(logs[7].contains("cache_entries=0"));
    assert!(logs[7].contains("cache_bytes=0"));
    assert_ne!(cache_id(dir_logs[0]), first_id);
    for log in &dir_logs[..6] {
        assert_eq!(cache_id(log), cache_id(dir_logs[0]));
    }
    assert_ne!(cache_id(dir_logs[6]), cache_id(dir_logs[0]));
    for (body, list) in logs.iter().zip(&dir_logs) {
        let id = |line: &str| {
            line.split_whitespace()
                .find(|field| field.starts_with("grep_id="))
                .unwrap()
                .to_owned()
        };
        assert_eq!(id(body), id(list));
    }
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
