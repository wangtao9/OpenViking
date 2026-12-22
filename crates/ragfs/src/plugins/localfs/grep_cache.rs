use std::fs::File;
use std::io::{self, Read};
use std::num::NonZeroUsize;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use lru::LruCache;

pub(super) const DEFAULT_MAX_ENTRIES: usize = 20000;
pub(super) const DEFAULT_MAX_FILE_BYTES: usize = 8192;

/// Counters owned by one grep invocation and shared only with its walk workers.
#[derive(Default)]
pub(super) struct GrepCacheStats {
    hits: AtomicUsize,
    misses: AtomicUsize,
}

impl GrepCacheStats {
    pub(super) fn record(&self, hit: bool) {
        let counter = if hit { &self.hits } else { &self.misses };
        counter.fetch_add(1, Ordering::Relaxed);
    }

    pub(super) fn snapshot(&self) -> (usize, usize, Option<f64>) {
        let hits = self.hits.load(Ordering::Relaxed);
        let misses = self.misses.load(Ordering::Relaxed);
        let total = hits + misses;
        (
            hits,
            misses,
            (total > 0).then(|| hits as f64 / total as f64),
        )
    }

    pub(super) fn log(&self, enabled: bool, callbacks: bool, failed: bool) {
        let (hits, misses, rate) = self.snapshot();
        let status = if !enabled {
            "disabled"
        } else if callbacks {
            "bypassed"
        } else if rate.is_none() {
            "no_lookups"
        } else {
            "active"
        };
        let grep_id = uuid::Uuid::new_v4().to_string();
        if let Some(rate) = rate {
            tracing::info!(
                operation = "grep",
                grep_id,
                cache_enabled = enabled,
                cache_status = status,
                cache_hits = hits,
                cache_misses = misses,
                cache_hit_rate = rate,
                failed,
                "grep cache summary",
            );
        } else {
            tracing::info!(
                operation = "grep",
                grep_id,
                cache_enabled = enabled,
                cache_status = status,
                cache_hits = hits,
                cache_misses = misses,
                failed,
                "grep cache summary",
            );
        }
    }
}

pub(super) struct GrepCache {
    ttl: Duration,
    max_file_bytes: usize,
    entries: Mutex<LruCache<PathBuf, (Instant, Arc<[u8]>)>>,
}

impl GrepCache {
    pub(super) fn new(ttl: Duration, max_entries: usize, max_file_bytes: usize) -> Self {
        Self {
            ttl,
            max_file_bytes,
            entries: Mutex::new(LruCache::new(NonZeroUsize::new(max_entries).unwrap())),
        }
    }

    pub(super) fn get(&self, path: &Path) -> Option<Arc<[u8]>> {
        let mut entries = self.entries.lock().unwrap();
        let (started, bytes) = entries.get(path)?;
        if started.elapsed() < self.ttl {
            return Some(Arc::clone(bytes));
        }
        entries.pop(path);
        None
    }

    /// Capture the bytes the searcher actually consumes. A limit or binary
    /// marker can end a successful search before the reader reaches EOF.
    pub(super) fn search_file(
        &self,
        path: &Path,
        file: &File,
        search: impl FnOnce(&mut dyn Read) -> io::Result<()>,
    ) {
        let started = Instant::now();
        let mut reader = CaptureReader {
            file,
            max_file_bytes: self.max_file_bytes,
            bytes: Some(Vec::new()),
            eof: false,
        };
        if search(&mut reader).is_err() || !reader.eof {
            return;
        }
        if let Some(bytes) = reader.bytes {
            let bytes = Arc::from(bytes);
            let mut entries = self.entries.lock().unwrap();
            // Independent misses can finish out of order. Keep the newer read.
            if started.elapsed() < self.ttl
                && entries.peek(path).is_none_or(|(other, _)| *other < started)
            {
                entries.put(path.to_owned(), (started, bytes));
            }
        }
    }
}

struct CaptureReader<'a> {
    file: &'a File,
    max_file_bytes: usize,
    bytes: Option<Vec<u8>>,
    eof: bool,
}

impl Read for CaptureReader<'_> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        let n = self.file.read(buf)?;
        if n == 0 {
            self.eof |= !buf.is_empty();
        } else if let Some(bytes) = &mut self.bytes {
            if n <= self.max_file_bytes - bytes.len() {
                bytes.extend_from_slice(&buf[..n]);
            } else {
                self.bytes = None;
            }
        }
        Ok(n)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn invocation_counters_are_independent_and_thread_safe() {
        let stats = GrepCacheStats::default();
        assert_eq!(stats.snapshot(), (0, 0, None));
        std::thread::scope(|scope| {
            for _ in 0..4 {
                scope.spawn(|| {
                    for _ in 0..100 {
                        stats.record(true);
                        stats.record(false);
                    }
                });
            }
        });
        assert_eq!(stats.snapshot(), (400, 400, Some(0.5)));
        assert_eq!(GrepCacheStats::default().snapshot(), (0, 0, None));
    }

    #[test]
    fn only_complete_successful_small_reads_are_cached() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("body");
        std::fs::write(&path, vec![b'x'; DEFAULT_MAX_FILE_BYTES]).unwrap();
        let cache = GrepCache::new(
            Duration::from_secs(180),
            DEFAULT_MAX_ENTRIES,
            DEFAULT_MAX_FILE_BYTES,
        );

        cache.search_file(&path, &File::open(&path).unwrap(), |r| {
            r.read_exact(&mut [0; 2])
        });
        assert!(cache.get(&path).is_none());
        cache.search_file(&path, &File::open(&path).unwrap(), |r| {
            io::copy(r, &mut io::sink())?;
            Err(io::Error::other("search failed"))
        });
        assert!(cache.get(&path).is_none());
        cache.search_file(&path, &File::open(&path).unwrap(), |r| {
            io::copy(r, &mut io::sink()).map(|_| ())
        });
        assert_eq!(cache.get(&path).unwrap().len(), DEFAULT_MAX_FILE_BYTES);

        let large = dir.path().join("large");
        std::fs::write(&large, vec![b'x'; DEFAULT_MAX_FILE_BYTES + 1]).unwrap();
        cache.search_file(&large, &File::open(&large).unwrap(), |r| {
            assert_eq!(
                io::copy(r, &mut io::sink())?,
                (DEFAULT_MAX_FILE_BYTES + 1) as u64
            );
            Ok(())
        });
        assert!(cache.get(&large).is_none());
    }

    #[test]
    fn configured_capacity_evicts_least_recently_used_file() {
        let dir = tempfile::tempdir().unwrap();
        let cache = GrepCache::new(Duration::from_secs(180), 2, 4);
        let paths = ["a", "b", "c"].map(|name| dir.path().join(name));
        for path in &paths[..2] {
            std::fs::write(path, b"body").unwrap();
            cache.search_file(path, &File::open(path).unwrap(), |r| {
                io::copy(r, &mut io::sink()).map(|_| ())
            });
        }
        assert!(cache.get(&paths[0]).is_some());
        std::fs::write(&paths[2], b"body").unwrap();
        cache.search_file(&paths[2], &File::open(&paths[2]).unwrap(), |r| {
            io::copy(r, &mut io::sink()).map(|_| ())
        });
        assert!(cache.get(&paths[0]).is_some());
        assert!(cache.get(&paths[1]).is_none());
        assert!(cache.get(&paths[2]).is_some());
    }
}
