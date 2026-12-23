use std::collections::VecDeque;
use std::ffi::OsString;
use std::fs;
use std::io;
use std::num::NonZeroUsize;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant};

use super::{CacheStats, DirConfig};
use lru::LruCache;

/// Names and types of immediate children, never descendants or file bodies.
#[derive(Clone)]
pub(crate) struct DirectoryChild {
    pub(crate) name: OsString,
    pub(crate) kind: fs::FileType,
}

struct Entry {
    started: Instant,
    children: Arc<[DirectoryChild]>,
    bytes: usize,
}

struct Data {
    entries: LruCache<PathBuf, Entry>,
    bytes: usize,
}

pub(crate) struct DirectoryCache {
    pub(crate) id: String,
    config: DirConfig,
    data: Mutex<Data>,
}

impl DirectoryCache {
    pub(crate) fn new(config: DirConfig) -> Self {
        Self {
            id: uuid::Uuid::new_v4().to_string(),
            data: Mutex::new(Data {
                entries: LruCache::new(NonZeroUsize::new(config.max_entries).unwrap()),
                bytes: 0,
            }),
            config,
        }
    }

    pub(crate) fn usage(&self) -> (usize, usize) {
        let data = self.data.lock().unwrap();
        (data.entries.len(), data.bytes)
    }

    fn get(&self, path: &Path) -> Option<Arc<[DirectoryChild]>> {
        let mut data = self.data.lock().unwrap();
        let entry = data.entries.get(path)?;
        if entry.started.elapsed() < Duration::from_secs(self.config.ttl_seconds) {
            return Some(Arc::clone(&entry.children));
        }
        if let Some(old) = data.entries.pop(path) {
            data.bytes -= old.bytes;
        }
        None
    }

    fn put(&self, path: PathBuf, started: Instant, children: Vec<DirectoryChild>, bytes: usize) {
        if started.elapsed() >= Duration::from_secs(self.config.ttl_seconds) {
            return;
        }
        let children = Arc::from(children);
        let mut data = self.data.lock().unwrap();
        if data
            .entries
            .peek(&path)
            .is_some_and(|other| other.started >= started)
        {
            return;
        }
        if let Some((_, old)) = data.entries.push(
            path,
            Entry {
                started,
                children,
                bytes,
            },
        ) {
            data.bytes -= old.bytes;
        }
        data.bytes += bytes;
    }

    pub(crate) fn children<'a>(
        &'a self,
        path: &Path,
        stats: &CacheStats,
    ) -> io::Result<DirectoryIter<'a>> {
        let cached = self.get(path);
        stats.record(cached.is_some());
        let started = Instant::now();
        let (source, capture) = match cached {
            Some(children) => (Source::Cached(children, 0), None),
            None => (Source::Live(fs::read_dir(path)?), Some((Vec::new(), 0))),
        };
        Ok(DirectoryIter {
            cache: self,
            path: path.to_owned(),
            started,
            source,
            capture,
        })
    }
}

enum Source {
    Cached(Arc<[DirectoryChild]>, usize),
    Live(fs::ReadDir),
}

/// Cold listings stream entries; only reaching directory EOF publishes a row.
/// Dropping early, IO errors or capacity overflow discard the capture.
pub(crate) struct DirectoryIter<'a> {
    cache: &'a DirectoryCache,
    path: PathBuf,
    started: Instant,
    source: Source,
    capture: Option<(Vec<DirectoryChild>, usize)>,
}

impl Iterator for DirectoryIter<'_> {
    type Item = DirectoryChild;

    fn next(&mut self) -> Option<Self::Item> {
        match &mut self.source {
            Source::Cached(children, index) => {
                let child = children.get(*index)?.clone();
                *index += 1;
                Some(child)
            }
            Source::Live(entries) => loop {
                let child = match entries.next() {
                    None => {
                        if let Some((children, bytes)) = self.capture.take() {
                            self.cache
                                .put(self.path.clone(), self.started, children, bytes);
                        }
                        return None;
                    }
                    Some(Err(_)) => {
                        self.capture = None;
                        continue;
                    }
                    Some(Ok(entry)) => match entry.file_type() {
                        Ok(kind) => DirectoryChild {
                            name: entry.file_name(),
                            kind,
                        },
                        Err(_) => {
                            self.capture = None;
                            continue;
                        }
                    },
                };
                if let Some((children, bytes)) = &mut self.capture {
                    let size = child.name.len() + std::mem::size_of::<DirectoryChild>();
                    if children.len() < self.cache.config.max_children {
                        children.push(child.clone());
                        *bytes += size;
                    } else {
                        self.capture = None;
                    }
                }
                return Some(child);
            },
        }
    }
}

pub(crate) struct DirectoryJob {
    pub(crate) path: PathBuf,
    pub(crate) depth: usize,
}

struct Work {
    jobs: VecDeque<DirectoryJob>,
    active: usize,
    stopped: bool,
}

/// Queue directory jobs only. File matching stays streaming within each job.
pub(crate) struct DirectoryQueue {
    work: Mutex<Work>,
    ready: Condvar,
}

impl DirectoryQueue {
    pub(crate) fn new(path: PathBuf) -> Self {
        Self {
            work: Mutex::new(Work {
                jobs: VecDeque::from([DirectoryJob { path, depth: 0 }]),
                active: 0,
                stopped: false,
            }),
            ready: Condvar::new(),
        }
    }

    pub(crate) fn next(&self) -> Option<DirectoryJob> {
        let mut work = self.work.lock().unwrap();
        loop {
            if work.stopped {
                return None;
            }
            if let Some(job) = work.jobs.pop_front() {
                work.active += 1;
                return Some(job);
            }
            if work.active == 0 {
                return None;
            }
            work = self.ready.wait(work).unwrap();
        }
    }

    pub(crate) fn push(&self, job: DirectoryJob) {
        let mut work = self.work.lock().unwrap();
        if !work.stopped {
            work.jobs.push_back(job);
            self.ready.notify_one();
        }
    }

    pub(crate) fn done(&self, stop: bool) {
        let mut work = self.work.lock().unwrap();
        work.active -= 1;
        if stop {
            work.stopped = true;
            work.jobs.clear();
        }
        self.ready.notify_all();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn config() -> DirConfig {
        DirConfig {
            ttl_seconds: 600,
            ..Default::default()
        }
    }

    #[test]
    fn each_row_contains_only_immediate_children_and_partial_reads_are_not_cached() {
        let root = tempfile::tempdir().unwrap();
        fs::create_dir(root.path().join("sub")).unwrap();
        fs::write(root.path().join("top.txt"), "a").unwrap();
        fs::write(root.path().join("sub/grandchild.txt"), "b").unwrap();
        let cache = DirectoryCache::new(config());
        let stats = CacheStats::default();
        let mut partial = cache.children(root.path(), &stats).unwrap();
        partial.next().unwrap();
        drop(partial);
        assert_eq!(cache.usage(), (0, 0));
        let children = cache
            .children(root.path(), &stats)
            .unwrap()
            .collect::<Vec<_>>();
        assert_eq!(children.len(), 2);
        assert!(children
            .iter()
            .any(|child| child.name == "sub" && child.kind.is_dir()));
        assert!(children
            .iter()
            .any(|child| child.name == "top.txt" && child.kind.is_file()));
        assert!(!children.iter().any(|child| child.name == "grandchild.txt"));
        assert_eq!(cache.usage().0, 1);
        let sub = root.path().join("sub");
        let children = cache.children(&sub, &stats).unwrap().collect::<Vec<_>>();
        assert_eq!(children.len(), 1);
        assert_eq!(children[0].name, "grandchild.txt");
        assert_eq!(cache.usage().0, 2);
        cache
            .data
            .lock()
            .unwrap()
            .entries
            .peek_mut(&sub)
            .unwrap()
            .started = Instant::now() - Duration::from_secs(600);
        assert!(cache.get(&sub).is_none());
        assert_eq!(cache.usage().0, 1);
    }

    #[test]
    fn max_children_discards_whole_row_without_truncating_listing() {
        let root = tempfile::tempdir().unwrap();
        fs::write(root.path().join("a"), "a").unwrap();
        fs::write(root.path().join("b"), "b").unwrap();
        let stats = CacheStats::default();
        let cache = DirectoryCache::new(DirConfig {
            max_children: 1,
            ..config()
        });
        for _ in 0..2 {
            assert_eq!(cache.children(root.path(), &stats).unwrap().count(), 2);
            assert_eq!(cache.usage(), (0, 0));
        }
        let cache = DirectoryCache::new(DirConfig {
            max_children: 2,
            ..config()
        });
        assert_eq!(cache.children(root.path(), &stats).unwrap().count(), 2);
        assert!(cache.get(root.path()).is_some());
    }

    #[test]
    fn max_entries_evicts_lru_directory_and_updates_bytes() {
        let root = tempfile::tempdir().unwrap();
        let stats = CacheStats::default();
        let size = std::mem::size_of::<DirectoryChild>() + 1;
        let cache = DirectoryCache::new(DirConfig {
            max_entries: 1,
            ..config()
        });
        for path in ["one", "two"] {
            fs::create_dir(root.path().join(path)).unwrap();
            fs::write(root.path().join(path).join("x"), "x").unwrap();
            assert_eq!(
                cache
                    .children(&root.path().join(path), &stats)
                    .unwrap()
                    .count(),
                1
            );
        }
        assert_eq!(cache.usage(), (1, size));
        assert!(cache.get(&root.path().join("one")).is_none());
        assert!(cache.get(&root.path().join("two")).is_some());
    }
}
