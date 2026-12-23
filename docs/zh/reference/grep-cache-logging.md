# grep 缓存命中率日志

LocalFS 每次原生 grep 调用结束时，以 INFO 级别输出一条
`message="grep cache summary"` 日志。日志使用 OV 配置的 Rust 日志输出目标；
正常 OV 启动流程会传入配置中的日志级别和输出位置。

先将 `storage.agfs.grep_cache_ttl_seconds` 设为正数，例如 180。
默认值 0 表示关闭缓存。缓存默认最多存放 20000 个文件，单文件最大 8192 字节。

正常统计的日志包含以下字段：

```text
message="grep cache summary" cache_bytes=20 cache_enabled=true cache_entries=4 cache_hit_rate=0.8 cache_hits=4 cache_id="固定实例ID" cache_misses=1 cache_status="active" failed=false grep_id="本次调用ID" operation="grep"
```

- `pid`：公共日志头中的进程 ID。不同 Core 的缓存相互独立。
- `grep_id`：这次 LocalFS grep 调用的唯一 ID，与 HTTP request_id 不同。
- `cache_id`：创建 GrepCache 时生成的固定 UUID。同一缓存的多条调用和工作线程共享该 ID；独立缓存、重新挂载或进程重启后创建的缓存有新 ID。缓存关闭时为 `-`。
- `cache_entries`：日志采样时，整份缓存仍持有的文件条目数。
- `cache_bytes`：同一时刻缓存仍持有的文件正文总字节数，不含路径、LRU 管理结构、分配器开销及在途读取持有的内容。
- `cache_hits`：本次调用成功复用缓存内容的次数。
- `cache_misses`：本次调用查询缓存未命中的次数，包含已过期、超过单文件大小上限等文件。
- `cache_hit_rate`：`cache_hits / (cache_hits + cache_misses)`，取值 0 到 1。
- `failed`：这次原生调用是否返回错误；计数反映错误发生前已经执行的缓存查询。

计数由本次调用的工作线程汇总，多个并发 grep 不会混入彼此的统计。
entries、bytes 是整份缓存的瞬时快照，使用增量计数，采样不会遍历全部条目。
它们会包含其他并发调用已经存入的文件，也包含已过期但尚未被访问或淘汰的条目。
因此不能把它们当作本次 grep 新增的内存，也不能把 bytes 当作进程 RSS。
超过大小上限、提前停止读取的文件也可能未命中；未命中不表示最终成功打开或读取文件。
因此，该命中率反映缓存对实际文件搜索的覆盖程度，并非仅统计符合入缓存条件的文件。

`cache_status` 为 `disabled` 表示缓存未开启；`bypassed` 表示内容回调绕过缓存；
`no_lookups` 表示调用没有执行缓存查询，例如 node_limit 为 0 或搜索范围为空。
这些日志的 hits、misses 为 0，省略 `cache_hit_rate`，不要当作 0% 命中率。

每条日志对应一次 LocalFS 原生调用。一个 OV 请求搜索多个范围时可能产生多条日志；
其他后端或 Python grep 回退路径不输出这条 LocalFS 日志。
本日志不传播 HTTP request_id，公共日志头可能显示 `request_id=-`。

查看文件日志：

```bash
rg 'grep cache summary' /path/to/openviking.log
```

统计时间窗口或多个 Core 时，计算
`sum(cache_hits) / (sum(cache_hits) + sum(cache_misses))`；
不要直接平均各条日志的命中率。只统计相应窗口内的日志，避免重复统计采集副本。

按 `cache_id` 去重可统计该窗口内使用过的独立缓存数。只查看同一实例的内存变化时，
跟踪该 ID 的 entries、bytes；多个缓存合计时，对每个 ID 取最近一条快照再相加，
不要累加同一缓存的所有历史快照。未执行 grep 的缓存不会出现在这些日志里，
历史 ID 也可能对应已销毁的实例，所以这不是当前存活缓存的完整清单。
