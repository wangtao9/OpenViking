use std::fs::File;
use std::io::{self, Read};
use std::num::NonZeroUsize;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use lru::LruCache;

pub(crate) const DEFAULT_MAX_ENTRIES: usize = 20000;
pub(crate) const DEFAULT_MAX_FILE_BYTES: usize = 16384;

pub(crate) struct FileContentCache {
    pub(crate) id: String,
    ttl: Duration,
    max_file_bytes: usize,
    data: Mutex<ContentCacheData>,
}

struct ContentCacheData {
    entries: LruCache<PathBuf, (Instant, Arc<[u8]>)>,
    bytes: usize,
}

impl FileContentCache {
    pub(crate) fn new(ttl: Duration, max_entries: usize, max_file_bytes: usize) -> Self {
        Self {
            id: uuid::Uuid::new_v4().to_string(),
            ttl,
            max_file_bytes,
            data: Mutex::new(ContentCacheData {
                entries: LruCache::new(NonZeroUsize::new(max_entries).unwrap()),
                bytes: 0,
            }),
        }
    }

    /// Snapshot the bodies still held by the cache, including expired entries
    /// that have not been accessed or evicted. Excludes in-flight reader copies.
    pub(crate) fn usage(&self) -> (usize, usize) {
        let data = self.data.lock().unwrap();
        (data.entries.len(), data.bytes)
    }

    pub(crate) fn get(&self, path: &Path) -> Option<Arc<[u8]>> {
        let mut data = self.data.lock().unwrap();
        let (started, bytes) = data.entries.get(path)?;
        if started.elapsed() < self.ttl {
            return Some(Arc::clone(bytes));
        }
        if let Some((_, bytes)) = data.entries.pop(path) {
            data.bytes -= bytes.len();
        }
        None
    }

    /// Capture the bytes the searcher actually consumes. A limit or binary
    /// marker can end a successful search before the reader reaches EOF.
    pub(crate) fn search_file(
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
            let bytes: Arc<[u8]> = Arc::from(bytes);
            let mut data = self.data.lock().unwrap();
            // Independent misses can finish out of order. Keep the newer read.
            if started.elapsed() < self.ttl
                && data
                    .entries
                    .peek(path)
                    .is_none_or(|(other, _)| *other < started)
            {
                let size = bytes.len();
                if let Some((_, (_, old))) = data.entries.push(path.to_owned(), (started, bytes)) {
                    data.bytes -= old.len();
                }
                data.bytes += size;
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
    fn only_complete_successful_small_reads_are_cached() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("body");
        std::fs::write(&path, vec![b'x'; DEFAULT_MAX_FILE_BYTES]).unwrap();
        let cache = FileContentCache::new(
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
        let cache = FileContentCache::new(Duration::from_secs(180), 2, 4);
        assert_eq!(cache.usage(), (0, 0));
        let paths = ["a", "b", "c"].map(|name| dir.path().join(name));
        for (path, content) in paths[..2].iter().zip([b"body".as_slice(), b"abc"]) {
            std::fs::write(path, content).unwrap();
            cache.search_file(path, &File::open(path).unwrap(), |r| {
                io::copy(r, &mut io::sink()).map(|_| ())
            });
        }
        assert_eq!(cache.usage(), (2, 7));
        assert!(cache.get(&paths[0]).is_some());
        std::fs::write(&paths[2], b"xy").unwrap();
        cache.search_file(&paths[2], &File::open(&paths[2]).unwrap(), |r| {
            io::copy(r, &mut io::sink()).map(|_| ())
        });
        assert!(cache.get(&paths[0]).is_some());
        assert!(cache.get(&paths[1]).is_none());
        assert!(cache.get(&paths[2]).is_some());
        assert_eq!(cache.usage(), (2, 6));
    }

    #[test]
    fn usage_tracks_replacement_and_lazy_expiry_with_active_readers() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("body");
        let cache = Arc::new(FileContentCache::new(Duration::from_secs(180), 2, 8));
        let clone = Arc::clone(&cache);
        let other = FileContentCache::new(Duration::from_secs(180), 2, 8);
        assert_eq!(cache.id, clone.id);
        assert_ne!(cache.id, other.id);
        std::fs::write(&path, b"four").unwrap();
        cache.search_file(&path, &File::open(&path).unwrap(), |r| {
            io::copy(r, &mut io::sink()).map(|_| ())
        });
        assert_eq!(cache.usage(), (1, 4));
        let active = cache.get(&path).unwrap();
        std::fs::write(&path, b"xx").unwrap();
        cache.search_file(&path, &File::open(&path).unwrap(), |r| {
            io::copy(r, &mut io::sink()).map(|_| ())
        });
        assert_eq!(cache.usage(), (1, 2));
        assert_eq!(&*active, b"four");
        cache
            .data
            .lock()
            .unwrap()
            .entries
            .peek_mut(&path)
            .unwrap()
            .0 = Instant::now() - cache.ttl;
        // Expiration alone does not remove a body until it is accessed.
        assert_eq!(cache.usage(), (1, 2));
        assert!(cache.get(&path).is_none());
        assert_eq!(cache.usage(), (0, 0));
        assert_eq!(&*active, b"four");
        assert_eq!(other.usage(), (0, 0));
    }
}
