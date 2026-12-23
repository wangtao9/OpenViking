# NAS 缓存配置与日志

`storage.agfs.nas_cache` 支持 `local` 和 `local_to_nas` 后端，每个 LocalFS
挂载各有独立缓存；进程之间不共享。名称表示 NAS 优化目标，不自动检测挂载类型。
Python 的 `storage.agfs.content_cache` 是另一份文本读取缓存，不受这些配置控制。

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

两类缓存的 TTL 默认都为 0（关闭），其他默认容量如上。修改配置后需重新创建挂载，
通常重启服务。旧 `grep_cache_*` 配置已移除，无兼容映射。

## 正文缓存

`content` 按文件路径缓存原始字节。`max_entries` 限制缓存文件数，
`max_entry_bytes` 限制单文件大小。只有成功读到 EOF 的完整文件才入缓存；
超过大小限制、读取错误或提前停止的文件继续按现有方式搜索。
命中后直接匹配缓存正文，跳过该文件的打开和读取。
目前普通 `read`、`ls` 和 `tree` 不使用这份 NAS 缓存。

## 目录缓存

每行缓存为“目录路径 → 直接 children 的名称和类型”，包括直接子目录和文件，
不包含孙子节点，也不包含文件正文。目录缓存按目录路径查找，
不同搜索根、深度和排除条件可以复用同一目录行；递归和过滤在遍历时处理。

例如，/a 包含 sub 目录和 top.txt，而 sub 中有 deep.txt：

~~~text
/a     → [sub(directory), top.txt(file)]
/a/sub → [deep.txt(file)]
~~~

冷读取按目录项流式返回；只有读取完整个目录才发布该行。提前停止或读取错误时
不保存不完整的行，已经读完的其他目录行可以继续复用。超过 max_children 的目录
仍完整流式读取，但丢弃整行缓存，不保存截断的 children；恰好等于上限时可以缓存。
热查询逐个查目录缓存，命中时跳过该目录的 opendir/readdir/releasedir。
隐藏文件、深度和排除路径在读取 children 后应用；排除的子目录不会递归打开。
普通 Unix grep 在关闭 ignore 文件探测时使用此遍历器
（local_to_nas 默认关闭，local 可设 grep_respect_ignore_files=false）。
开启 ignore 规则或使用内容回调时保留原有遍历路径，目录日志标记为 bypassed。
目前普通 read、ls 和 tree 尚未接入目录缓存。

- max_entries：最多缓存多少个目录，默认 10000。
- max_children：单个目录允许缓存的直接子项数，默认 5000。

目录数达到 max_entries 后按 LRU 淘汰，目录数据不设字节容量限制。
日志中的 cache_bytes 仍估算子项名称的编码字节数加子项结构槽位大小，
不含缓存键、分配器和其他管理开销。entries 不是搜索范围数，
也不是所有文件的总数；它是缓存中持有的目录行数。

## TTL 与一致性

每个目录独立过期。有效期从开始读取该目录时计时，命中不续期。
过期后访问会重新读取直接 children；未访问的过期行可能留到下一次访问或淘汰。
文件增删、重命名、子项类型和目录访问权限变化在 TTL 内可能未立即反映；
已缓存的目录不会重新检查逐目录访问权限。正文 TTL 内也可能复用旧内容。
缓存行不持有目录句柄，不将目录保持为打开状态。

## 每条 grep 的日志

每次 LocalFS 原生 grep 完成后，使用 OV 配置的 Rust 日志目标输出两条 INFO 日志，
分别带 `cache_type="content"` 和 `cache_type="dir"`；两条共享同一 `grep_id`。

```text
message="nas cache summary" cache_bytes=20 cache_enabled=true cache_entries=4 cache_hit_rate=0.8 cache_hits=4 cache_id="正文实例UUID" cache_misses=1 cache_status="active" cache_type="content" failed=false grep_id="调用UUID" operation="grep"
message="nas cache summary" cache_bytes=185 cache_enabled=true cache_entries=1 cache_hit_rate=1.0 cache_hits=1 cache_id="目录实例UUID" cache_misses=0 cache_status="active" cache_type="dir" failed=false grep_id="调用UUID" operation="grep"
```

- `cache_id`：缓存创建时分配的固定 UUID；不同类型、独立挂载、重新创建都有新 ID。
- `cache_hits` / `cache_misses`：本次调用的计数。正文按文件计数；目录按被访问的目录计数。
- `cache_hit_rate`：hits / (hits + misses)，0～1。正文未命中也包含无法入缓存的文件，
  未命中不保证最终成功打开或读取。
- `cache_entries` / `cache_bytes`：整份缓存的瞬时容量快照，按增量计数，采样不遍历全部条目。
  正文 entries 是文件数，目录 entries 是目录行数；bytes 分别是正文总字节数和目录 children 的估算大小。
  包含未移除的过期条目，不包含管理结构、分配器及在途读取开销，不等于进程 RSS。
- `cache_status`：`disabled` 为未开启，`bypassed` 为内容回调，`no_lookups` 为没有查询。
  这些状态不输出命中率，不能当作 0%。
- `failed`：本次原生调用是否返回错误。公共日志头中的 pid 标识进程；
  HTTP request_id 未传播到这里，可能显示 `-`。

```bash
rg 'nas cache summary' /path/to/openviking.log
```

一个 OV 请求搜索多个范围时可能有多组日志。其他后端和 Python grep 回退路径不输出此日志。
统计命中率时按 cache_type 分组，以 sum(hits)/(sum(hits)+sum(misses)) 计算，
不要平均比例或混合两个类型。按 cache_id 去重可数出窗口内使用过的独立缓存；
合计容量时每个 ID 只取最近的快照，不能累加历史快照。未执行 grep 的缓存不会出现，
历史 ID 也可能属于已销毁实例，因此日志不是当前存活缓存的完整清单。
