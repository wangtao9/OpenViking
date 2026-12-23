# Grep cache hit-rate logs

LocalFS emits one INFO log with `message="grep cache summary"` when each native
grep invocation completes. It uses the configured Rust logging destination;
normal OV initialization passes the configured log level and output.

Set `storage.agfs.grep_cache_ttl_seconds` to a positive value, for example 180.
Its default, 0, disables caching. The cache defaults to 20000 files per mount,
with a maximum eligible file size of 8192 bytes.

An active summary contains:

```text
message="grep cache summary" cache_bytes=20 cache_enabled=true cache_entries=4 cache_hit_rate=0.8 cache_hits=4 cache_id="instance UUID" cache_misses=1 cache_status="active" failed=false grep_id="invocation UUID" operation="grep"
```

- `pid`: process ID in the common log header. Core processes have independent caches.
- `grep_id`: unique ID of this LocalFS invocation, separate from HTTP request_id.
- `cache_id`: UUID assigned when GrepCache is created, shared by all invocations and workers using that cache. Independent caches, remounts and process restarts create new IDs. A disabled cache reports `-`.
- `cache_entries`: number of file entries held by the entire cache at sampling time.
- `cache_bytes`: sum of body lengths held by that cache at the same instant, in bytes. Excludes keys, LRU bookkeeping, allocator overhead and content held by in-flight readers.
- `cache_hits`: successful content-cache lookups in this invocation.
- `cache_misses`: unsuccessful lookups, including expired entries and files exceeding the size limit.
- `cache_hit_rate`: `cache_hits / (cache_hits + cache_misses)`, between 0 and 1.
- `failed`: whether the native invocation returned an error. Counts include lookups before that error.

Each invocation owns its counters and shares them only with its own walk workers.
Concurrent grep calls do not contribute to each other's counts. Files exceeding
the size limit or stopping before EOF can miss the cache; a miss does not guarantee
a successful file open or read. The rate measures coverage of actual file searches,
including files that cannot be cached.

Entries and bytes are snapshots of the whole cache, maintained incrementally;
sampling does not traverse the entries. They include files stored by concurrent
calls and expired entries not yet accessed or evicted. They do not measure bytes
newly allocated by this invocation or total process RSS.

`cache_status="disabled"` indicates an unconfigured cache; `"bypassed"` indicates
content callbacks; `"no_lookups"` indicates no lookups, such as a zero node_limit
or an empty scope. These logs have zero hits and misses and omit `cache_hit_rate`.
Do not treat them as a 0% hit rate.

Each log represents one native LocalFS call. An OV request searching multiple
scopes can produce multiple summaries. Other backends and the Python grep fallback
do not emit this LocalFS log. HTTP request_id is not propagated here, so the common
header may show `request_id=-`.

To inspect file logs:

```bash
rg 'grep cache summary' /path/to/openviking.log
```

For a time window or multiple Core processes, use
`sum(cache_hits) / (sum(cache_hits) + sum(cache_misses))`.
Do not average individual rates or count duplicate copies of collected logs.

Deduplicate `cache_id` to count independent caches observed in the window. Track
entries and bytes for one ID to inspect its growth. For multiple caches, sum one
latest snapshot per ID, not every historical log. Caches unused by grep do not
appear, and historical IDs may belong to destroyed instances; this is not a
complete inventory of currently live caches.
