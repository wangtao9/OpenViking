# NAS cache configuration and logs

`storage.agfs.nas_cache` supports the `local` and `local_to_nas` backends. Each
LocalFS mount owns independent caches; processes do not share them. The name
describes the NAS optimization goal and does not enable automatic mount detection.
Python's `storage.agfs.content_cache` is a separate text-read cache.

```json
{
  "storage": {
    "agfs": {
      "backend": "local_to_nas",
      "nas_cache": {
        "content": {
          "ttl_seconds": 180,
          "max_entries": 20000,
          "max_entry_bytes": 16384
        },
        "dir": {
          "ttl_seconds": 180,
          "max_entries": 10000,
          "max_children": 5000
        }
      }
    }
  }
}
```

Both TTLs default to 0 (disabled); the other default limits are shown above.
Recreate mounts, usually by restarting the service, to apply changes.
The old `grep_cache_*` configuration fields have been removed without aliases.

## Content cache

`content` stores complete raw file bytes by path. `max_entries` limits the number
of files; `max_entry_bytes` limits eligible file size. Only successful reads that
reach EOF enter the cache. Oversized files, read failures and early stops retain
the existing search behavior. Hits match cached bytes without opening the file.
Ordinary `read`, `ls` and `tree` do not use this NAS cache.

## Directory cache

Each row maps a directory path to the names and types of its immediate children,
including child directories and files. Grandchildren and file bodies are excluded.
Rows are keyed only by directory path, so different scopes, depths and exclusions
reuse the same row. Recursion and filters apply while traversing those children.

~~~text
/a     → [sub(directory), top.txt(file)]
/a/sub → [deep.txt(file)]
~~~

Cold listings stream entries and publish only after reaching directory EOF.
Early stops or read errors discard incomplete captures; completed directory rows
remain reusable. Directories exceeding max_children still stream all children,
but discard the entire capture; no truncated row is cached. A directory with
exactly max_children children is eligible for caching.
A hit skips that directory's opendir/readdir/releasedir. Hidden, depth and exclusion
filters apply before recursing. The cached walker serves ordinary Unix grep when
ignore-file discovery is disabled (local_to_nas defaults to this behavior;
local can set grep_respect_ignore_files=false). Ignore-enabled and callback
scans use the original walker and report the directory cache as bypassed.
Ordinary read, ls and tree do not yet use this cache.

- max_entries: maximum cached directories, default 10000.
- max_children: maximum immediate children cached per directory, default 5000.

LRU evicts directories when max_entries is reached. There is no byte capacity limit
for directory data. The cache_bytes log still estimates encoded name lengths and
child-structure slots, excluding keys, allocator and other bookkeeping overhead.
Entries count directory rows, not scopes or the total number of files.

## TTL and consistency

Directories expire independently. TTL starts when reading that directory and is
not renewed on a hit. Lookup after expiry refreshes immediate children; untouched
expired rows can remain until lookup or eviction. Changes to files, names, child
types and directory permissions can be delayed by a TTL. Cached listings do not
recheck each directory's access permissions. Content has its own TTL.
Cache rows retain child data, not open directory handles.

## Per-invocation logs

Each LocalFS native grep emits two INFO events to the configured Rust log target,
with `cache_type="content"` and `cache_type="dir"`, sharing one `grep_id`.

```text
message="nas cache summary" cache_bytes=20 cache_enabled=true cache_entries=4 cache_hit_rate=0.8 cache_hits=4 cache_id="content UUID" cache_misses=1 cache_status="active" cache_type="content" failed=false grep_id="invocation UUID" operation="grep"
message="nas cache summary" cache_bytes=185 cache_enabled=true cache_entries=1 cache_hit_rate=1.0 cache_hits=1 cache_id="directory UUID" cache_misses=0 cache_status="active" cache_type="dir" failed=false grep_id="invocation UUID" operation="grep"
```

- `cache_id`: stable UUID per cache; independent mounts, types and recreated caches have distinct IDs.
- `cache_hits` / `cache_misses`: per-invocation file lookups for content, directory lookups for dir.
- `cache_hit_rate`: hits/(hits+misses), 0–1. Content misses include ineligible files
  and do not guarantee successful file opens or reads.
- `cache_entries` / `cache_bytes`: incrementally maintained whole-cache snapshots,
  without traversing entries. Entries count files or directory rows, respectively;
  bytes count content or estimated child data size. Expired retained entries are included, but
  bookkeeping, allocator overhead and in-flight reads are excluded. This is not RSS.
- `cache_status`: `disabled`, `bypassed` for callbacks, or `no_lookups` for no queries
  omit the rate; do not treat them as zero-percent hits.
- `failed`: native invocation returned an error. The header carries pid;
  HTTP request_id is not propagated and may show `-`.

```bash
rg 'nas cache summary' /path/to/openviking.log
```

Multi-scope OV requests can emit multiple pairs. Other backends and the Python
fallback do not emit these logs. Group by cache_type and aggregate sums of hits
and misses, rather than averaging ratios or mixing cache types. Deduplicate
cache_id to count observed caches; sum only the latest usage snapshot per ID.
Unused caches do not appear and historical IDs can belong to destroyed instances,
so logs do not constitute a complete inventory of live caches.
