pub(super) mod content;
mod dir;

pub(super) use dir::{DirectoryCache, DirectoryJob, DirectoryQueue};

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::Duration;

use serde::Deserialize;

use crate::core::errors::{Error, Result};
use crate::core::types::{ConfigValue, PluginConfig};
use content::FileContentCache;

#[derive(Clone, Default)]
pub(super) struct NasCache {
    pub(super) content: Option<Arc<FileContentCache>>,
    pub(super) dir: Option<Arc<DirectoryCache>>,
}

impl NasCache {
    pub(super) fn new(config: NasCacheConfig) -> Self {
        Self {
            content: (config.content.ttl_seconds > 0).then(|| {
                Arc::new(FileContentCache::new(
                    Duration::from_secs(config.content.ttl_seconds),
                    config.content.max_entries,
                    config.content.max_entry_bytes,
                ))
            }),
            dir: (config.dir.ttl_seconds > 0).then(|| Arc::new(DirectoryCache::new(config.dir))),
        }
    }
}

#[derive(Deserialize, Default)]
#[serde(default, deny_unknown_fields)]
pub(super) struct NasCacheConfig {
    pub(super) content: ContentConfig,
    pub(super) dir: DirConfig,
}

#[derive(Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct ContentConfig {
    pub(super) ttl_seconds: u64,
    pub(super) max_entries: usize,
    pub(super) max_entry_bytes: usize,
}

impl Default for ContentConfig {
    fn default() -> Self {
        Self {
            ttl_seconds: 0,
            max_entries: 20000,
            max_entry_bytes: 16384,
        }
    }
}

#[derive(Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct DirConfig {
    pub(super) ttl_seconds: u64,
    pub(super) max_entries: usize,
    pub(super) max_children: usize,
}

impl Default for DirConfig {
    fn default() -> Self {
        Self {
            ttl_seconds: 0,
            max_entries: 10000,
            max_children: 5000,
        }
    }
}

impl NasCacheConfig {
    pub(super) fn parse(config: &PluginConfig) -> Result<Self> {
        let value = match config.params.get("nas_cache") {
            None => return Ok(Self::default()),
            Some(ConfigValue::Json(value)) => value.clone(),
            Some(_) => return Err(Error::config("nas_cache must be a JSON object")),
        };
        let result: Self = serde_json::from_value(value)
            .map_err(|error| Error::config(format!("invalid nas_cache: {error}")))?;
        if result.content.max_entries == 0
            || result.content.max_entry_bytes == 0
            || result.dir.max_entries == 0
            || result.dir.max_children == 0
        {
            return Err(Error::config(
                "nas_cache capacity limits must be positive integers",
            ));
        }
        Ok(result)
    }
}

#[derive(Default)]
pub(super) struct CacheStats {
    hits: AtomicUsize,
    misses: AtomicUsize,
}

impl CacheStats {
    pub(super) fn record(&self, hit: bool) {
        let counter = if hit { &self.hits } else { &self.misses };
        counter.fetch_add(1, Ordering::Relaxed);
    }

    fn log(
        &self,
        info: Option<(&str, usize, usize)>,
        kind: &str,
        grep_id: &str,
        callbacks: bool,
        failed: bool,
    ) {
        let hits = self.hits.load(Ordering::Relaxed);
        let misses = self.misses.load(Ordering::Relaxed);
        let enabled = info.is_some();
        let (cache_id, entries, bytes) = info.unwrap_or(("-", 0, 0));
        let status = if !enabled {
            "disabled"
        } else if callbacks {
            "bypassed"
        } else if hits + misses == 0 {
            "no_lookups"
        } else {
            "active"
        };
        if hits + misses > 0 {
            tracing::info!(
                operation = "grep",
                grep_id,
                cache_type = kind,
                cache_enabled = enabled,
                cache_id,
                cache_entries = entries,
                cache_bytes = bytes,
                cache_status = status,
                cache_hits = hits,
                cache_misses = misses,
                cache_hit_rate = hits as f64 / (hits + misses) as f64,
                failed,
                "nas cache summary",
            );
        } else {
            tracing::info!(
                operation = "grep",
                grep_id,
                cache_type = kind,
                cache_enabled = enabled,
                cache_id,
                cache_entries = entries,
                cache_bytes = bytes,
                cache_status = status,
                cache_hits = hits,
                cache_misses = misses,
                failed,
                "nas cache summary",
            );
        }
    }
}

pub(super) struct NasCacheStats {
    pub(super) content: CacheStats,
    pub(super) dir: CacheStats,
    grep_id: String,
}

impl Default for NasCacheStats {
    fn default() -> Self {
        Self {
            content: CacheStats::default(),
            dir: CacheStats::default(),
            grep_id: uuid::Uuid::new_v4().to_string(),
        }
    }
}

impl NasCacheStats {
    pub(super) fn log(&self, cache: &NasCache, callbacks: bool, dir_bypassed: bool, failed: bool) {
        let content = cache.content.as_ref().map(|cache| {
            let (entries, bytes) = cache.usage();
            (cache.id.as_str(), entries, bytes)
        });
        let lists = cache.dir.as_ref().map(|cache| {
            let (entries, bytes) = cache.usage();
            (cache.id.as_str(), entries, bytes)
        });
        self.content
            .log(content, "content", &self.grep_id, callbacks, failed);
        self.dir.log(
            lists,
            "dir",
            &self.grep_id,
            callbacks || dir_bypassed,
            failed,
        );
    }
}
