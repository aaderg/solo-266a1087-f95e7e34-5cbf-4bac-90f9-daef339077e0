# HTTP API 参考

基础地址默认 `http://localhost:8080`。所有请求/响应体除文件与镜像字节流外均为
UTF-8 JSON。文件路径使用 `/` 分隔的纯 8.3 分量（例如 `SUBDIR/INSIDE.TXT`）。

## 错误模型

校验类失败返回 HTTP `422 Unprocessable Entity`；不存在返回 `404`；冲突返回
`409`；请求格式错误返回 `400`。错误体：

```json
{ "error": "<machine_code>", "detail": "<human message>",
  "offset": 1234, "cluster": 7 }
```

`offset` 是相对镜像起点的绝对字节偏移，`cluster` 是数据区逻辑簇号（从 2 起）。
二者至少出现一个。错误码：

| code | 触发条件 |
| --- | --- |
| `invalid_signature` | 引导扇区 0xAA55 签名或跳转指令非法 |
| `invalid_bpb` | BPB 字段非法（扇区大小、簇大小、FAT 数、介质描述符等） |
| `truncated_image` | 实际字节数小于 BPB 描述的镜像大小 |
| `fat_mismatch` | 双 FAT 内容不一致 |
| `bad_cluster_chain` | 簇链成环、链中出现空闲/保留值、FAT 头两个保留项非法 |
| `directory_cycle` | 同一目录簇可从两个父项到达（目录图成环） |
| `bad_cluster_reference` | 簇号越界、链入坏簇标记 0xFFF7 |
| `cross_linked_cluster` | 两个目录项的链共用同一簇 |
| `orphan_cluster` | 存在非空闲 FAT 项但无任何目录项引用 |
| `bad_directory_entry` | LFN 项、重复名、缺 `.`/`..`、`.`/`..` 错指等 |
| `length_cluster_mismatch` | 文件大小所需簇数与实际链长不符 |
| `allocation_failed` | 空闲总量或连续段不足、目录槽满 |
| `invalid_partition_table` | MBR/EBR 分区表项字段非法（状态字节、零长度等） |
| `invalid_ebr_chain` | EBR 链成环、不前进、越界、链接类型非法或含多余项 |
| `partition_overlap` | 分区互相重叠或越过卡尾 |
| `no_fat16_partition` | 整卡上找不到 0x04/0x06/0x0E 的 FAT16 分区 |
| `multiple_fat16_partitions` | 整卡存在不止一个 FAT16 卷（含藏在他类分区里的卷） |
| `nested_disk` | 非 FAT16 分区内部嵌套了整盘 / 分区表 |
| `invalid_resize` | 调容目标非法：簇数越 FAT16 上下限、缩容空间不足、撞后继分区 |
| `bad_request` | 调容等请求本身格式非法（400） |
| `not_found` / `conflict` / `invalid_name` | 路径与 8.3 命名问题 |

坏盘导入时**只写临时文件**，校验失败即删除，已存在的同名盘保持不变，服务继续
服务后续请求。

对于整卡镜像，`offset` 是**整卡偏移**（含 MBR/EBR/分区前的字节），`cluster` 仍是
该 FAT16 卷的数据区逻辑簇号。

---

## 端点

### GET /health
`200 {"status":"ok"}`

### GET /disks
```json
{ "disks": [ { "name": "frag", "size": 8388608, "modified": 1796855515 } ] }
```

### POST /disks/{name}/import[?overwrite=1]
- 请求体：原始镜像字节，需带 `Content-Length`。
- `name`：1–63 字符，字母数字开头，仅含字母数字、`.`、`_`、`-`，不含 `.img`。
- 先流式落临时文件 → 全量校验 → 原子替换。成功 `201`：
```json
{ "name": "frag", "size": 8388608,
  "stats": { "total_clusters": 8143, "free_clusters": 8097,
    "used_clusters": 46, "bad_clusters": 0,
    "largest_contiguous_free": 850, "bytes_per_cluster": 1024 } }
```
- 同一端点同时接受**整卡镜像**（512 字节扇区 MBR，可选 0x05/0x0F 扩展分区的 EBR
  逻辑分区链，一个 0x04/0x06/0x0E FAT16 引导区）。此时响应额外带 `card`：
```json
{ "name": "card", "size": 67108864, "stats": { "...": "..." },
  "card": { "scheme": "primary", "bytes_per_sector": 512,
    "partition_count": 1, "extended_start_lba": null,
    "fat16_start_lba": 2048, "fat16_sectors": 16384,
    "fat16_offset": 1048576,
    "partitions": [ {"index": 0, "type": "0x06", "start_lba": 2048,
                     "sectors": 16384, "fat16": true, "logical": false} ] } }
```
  `partition_count` 计入扩展分区容器本身，`partitions` 只列实际分区项
  （逻辑分区带 `"logical": true`）。FAT16 卷按引导扇区内容识别，不只看类型字节。
  MBR 缺 0xAA55、FAT16 引导区缺签名或跳转非法、EBR 链越界/成环/不前进/含多余
  项、分区重叠或截断、出现多个 FAT16 卷、或非 FAT16 分区里嵌了盘，均 `422`，
  服务照常存活、原盘不变。

### GET /disks/{name}
返回几何（扇区/簇大小、FAT 扇区数、根目录项数、介质描述符等）与簇统计。
整卡镜像额外带 `volume_offset`（FAT16 卷在文件中的字节偏移）与 `card` 摘要。

### GET /disks/{name}/stats
```json
{ "total_clusters": 8143, "free_clusters": 8097, "used_clusters": 46,
  "bad_clusters": 0, "largest_contiguous_free": 850,
  "bytes_per_cluster": 1024 }
```

### GET /disks/{name}/tree
```json
{ "name": "/", "type": "directory", "children": [
  { "name": "REAL1.TXT", "type": "file", "first_cluster": 5, "size": 3209 },
  { "name": "SUBDIR", "type": "directory", "first_cluster": 20,
    "children": [ {"name":"INSIDE.TXT","type":"file","first_cluster":21,
                   "size": 4151} ] } ] }
```

### GET /disks/{name}/sha256
流式计算整盘摘要：`200 {"name":"frag","size":8388608,"sha256":"…"}`

### GET /disks/{name}/export
流式返回完整镜像（`application/octet-stream`）。整卡镜像导出的是整卡（含 MBR、
非 FAT16 分区、引导码与未动间隙），可直接重新导入且逐字节一致。整个导出期间
持有该盘读锁，并发导出看到同一盘面；与写操作互斥。

### POST /disks/{name}/resize?sectors=N
对裸盘或整卡中的唯一 FAT16 卷在线调容，`N` 为 FAT16 卷的新扇区数（也可用
`clusters=` 或 `size_bytes=`，或 JSON 请求体 `{"sectors": N}`）：
```json
{ "before": { "total_clusters": 8143, "...": "...", "total_sectors": 16384 },
  "after":  { "total_clusters": 12223, "...": "...", "total_sectors": 24576 },
  "volume": { "offset": 1048576, "total_sectors": 24576,
              "fat_size_sectors": 32, "clusters_migrated": 0 },
  "card":   { "...": "整卡摘要（仅整卡镜像）" },
  "size": 12582912 }
```
- 扩缩均须落在 FAT16 合法簇数 `4085..65524` 内；FAT 大小按需重算。
- **缩容**：先把超出新簇上限的已占簇迁入低区空闲簇（`clusters_migrated`），空间
  不足或目标低于 FAT16 下限报 `422 invalid_resize`，原盘不变。
- **整卡**：更新该分区表项扇区数；若它是卡的最后一个结构，卡尾文件长度同步伸缩；
  若是扩展分区里的最后一个逻辑分区，外层扩展分区项也同步伸缩；增长撞上后继
  分区/EBR 报 `422`。非 FAT16 分区、引导码与未动间隙逐字节保持。
- 调容与普通写一样走临时文件 + `fsync` + 原子替换，提交后立即全量重校验。

### POST /disks/{name}/compact
把全部已分配簇在线搬移到数据区连续前缀。返回前后统计：
```json
{ "before": {"largest_contiguous_free": 850, "free_clusters": 8097, "...": "..."},
  "after":  {"largest_contiguous_free": 8097, "free_clusters": 8097, "...": "..."} }
```
所有文件内容与 SHA-256 不变；双 FAT、首簇、子目录 `.`/`..` 同步更新。

### POST /disks/{name}/directories/{path}
创建子目录，自动写入正确的 `.`（指向自身）与 `..`（指向父目录，根为 0）。
`201 {"path":"/NEWDIR","first_cluster":48}`

### GET /disks/{name}/files/{path}[?sha256=1]
流式返回文件字节，`Content-Length` 为文件精确长度。加 `sha256=1` 时在字节流末尾
追加一行 `# sha256=<hex>` 摘要（不缓冲整个文件）。

### POST /disks/{name}/files/{path}[?contiguous=1]
- 请求体即文件字节，需带 `Content-Length`。
- 覆盖已存在文件时先释放其旧簇；当合并后的总空闲足够但连续段不足，且
  `contiguous=1` 时，自动在线搬移既有簇腾出连续段。
- 不带 `contiguous=1` 时允许使用非连续空闲簇。
```json
{ "name": "BIG.DAT", "first_cluster": 48, "size": 1228800,
  "clusters": 1200, "contiguous": true,
  "stats": { "...": "写入后的最新簇统计" } }
```

### DELETE /disks/{name}/files/{path}
删除文件或空目录（非空目录返回 `bad_directory_entry`），释放整条簇链并把目录
槽首字节标为 `0xE5`。返回删除后的簇统计。

### DELETE /disks/{name}
从持久卷删除整盘。

---

## 并发与一致性

- 每盘独立一把写优先读写锁：读/导出可并发，写互斥且优先于新到的读。
- 所有写事务走同卷临时文件，`fsync` 后 `os.replace` 原子发布；强停只可能留下
  临时文件，下次启动清理，发布盘始终完整可校验。
- 导入与导出都按 64 KiB 块流式处理，请求再大也不会把整盘载入内存。

## curl 示例

```bash
# 导入
curl -X POST --data-binary @samples/valid-fragmented.img \
  http://localhost:8080/disks/frag/import

# 查统计与文件树
curl http://localhost:8080/disks/frag/stats
curl http://localhost:8080/disks/frag/tree

# 要求连续簇写入（必要时在线重排）
curl -X POST --data-binary @big.bin \
  "http://localhost:8080/disks/frag/files/BIG.DAT?contiguous=1"

# 读、删、导出、重导入
curl http://localhost:8080/disks/frag/files/REAL1.TXT -o real1.bin
curl -X DELETE http://localhost:8080/disks/frag/files/REAL1.TXT
curl http://localhost:8080/disks/frag/export -o copy.img
curl -X POST --data-binary @copy.img \
  http://localhost:8080/disks/copy/import
```
