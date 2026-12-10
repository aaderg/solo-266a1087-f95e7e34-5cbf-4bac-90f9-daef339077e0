# FAT16 校验与连续簇重排 HTTP API

一个**零第三方依赖**（仅 Python 3.11 标准库）的 FAT16 镜像校验、在线碎片重排与
文件管理 HTTP 服务。支持 512 字节扇区、双 FAT、纯 8.3 目录项的 FAT16 镜像，
所有磁盘持久化在可挂载的卷上，写操作走临时文件 + 原子替换，崩溃只暴露完整
「前态」或「后态」。

## 能力概览

- **严格校验并拒收坏盘**：签名/BPB 非法、镜像截断、双 FAT 失配、簇链成环、
  目录成环、坏簇/越界引用、跨项共簇（交叉链接）、孤儿簇、`.`/`..` 错指、
  文件长度与簇数不符。每个错误都带 **字节偏移或簇号**。
- **合法盘可查**：总簇数、空闲簇、坏簇、**最大连续空闲簇**、几何信息与文件树。
- **按路径读 / 删 / 写文件**，写时可选 `contiguous=1` 要求连续簇。
- **在线连续簇重排（compaction）**：当「计入被覆写旧簇后总空闲够用、但连续
  段不足」时，自动搬移既有簇腾出连续段，并同步双 FAT、目录项首簇、子目录
  `.` 与 `..` 指针；其它文件内容与 SHA-256 保持不变。
- **并发流式整盘导出**：持读锁锁定起始盘面；导出文件可重新导入，必过校验且
  全文件逐字节一致。
- **有界内存**：只缓存 FAT（FAT16 上限约 128 KiB）与目录元数据，簇载荷一律
  以 64 KiB 定长块流式搬运，额外内存峰值不随镜像字节长度增长。
- **崩溃一致性**：写事务在同卷临时文件上完成，`fsync` 后 `os.replace` 原子
  发布；强停重启后清理残留临时文件，只呈现完整前态或后态，进程持续服务。

## 目录结构

```
app/
  fat16/
    geometry.py    # BPB 几何、8.3 命名规则与常量
    parser.py      # 流式解析 + 全量结构校验
    builder.py     # 镜像构建器（样本生成/损坏注入）
    editor.py      # 事务化编辑、簇搬移、在线重排、双 FAT 同步
    locking.py     # 写优先读写锁
    store.py       # 持久卷管理、导入校验、原子发布
    errors.py      # 带偏移/簇号的结构化错误
    http_api.py    # 纯标准库 HTTP API
  main.py          # 服务入口
scripts/
  make_samples.py  # 生成合法碎片盘与 12 类坏盘样本
samples/           # 随仓库发布的样本镜像 + manifest.json
tests/             # 42 个单元/集成/可靠性测试（unittest）
docker/entrypoint.sh
Dockerfile
docker-compose.yml
```

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 服务监听 http://localhost:8080 ，持久卷 fat16-data 挂载到容器 /data
# 首次启动自动把合法样本盘导入卷（已存在则跳过）
```

不使用 Docker：

```bash
python3 -m app.main                      # 默认 0.0.0.0:8080，数据目录 /data
FAT16_PORT=9000 FAT16_DATA_DIR=./data python3 -m app.main
```

## 生成样本

```bash
python3 scripts/make_samples.py samples
# 产出 valid-fragmented.img / valid-small.img 与 bad-01..bad-13 共 15 个镜像，
# 并写 manifest.json（含每个镜像的 sha256、统计与校验错误码）。
```

## 运行测试

```bash
./run_tests.sh        # 重新生成样本并运行全部 42 个测试
# 或：
python3 tests/test_fat16.py
python3 tests/test_http_api.py
python3 tests/test_reliability.py
```

## HTTP API 摘要

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 存活探针 |
| GET | `/disks` | 列出已持久化的盘 |
| POST | `/disks/{name}/import[?overwrite=1]` | 流式上传镜像，**先全量校验再原子落盘** |
| GET | `/disks/{name}` | 几何 + 簇统计 |
| GET | `/disks/{name}/stats` | 总/空闲/坏簇、最大连续空闲簇 |
| GET | `/disks/{name}/tree` | 纯 8.3 文件树 |
| GET | `/disks/{name}/sha256` | 整盘 SHA-256（流式） |
| GET | `/disks/{name}/export` | 流式整盘导出（持读锁锁定盘面） |
| POST | `/disks/{name}/compact` | 在线把所有簇搬到数据区连续前缀 |
| POST | `/disks/{name}/directories/{path}` | 建目录（写 `.`/`..`） |
| GET | `/disks/{name}/files/{path}` | 按路径流式读文件 |
| POST | `/disks/{name}/files/{path}[?contiguous=1]` | 流式写/覆写文件 |
| DELETE | `/disks/{name}/files/{path}` | 删文件/空目录并释放簇 |
| DELETE | `/disks/{name}` | 删除整盘 |

详见 [API.md](API.md)。校验失败统一返回 `422`，错误体形如：

```json
{ "error": "bad_cluster_chain", "detail": "cluster chain loops at cluster 2",
  "cluster": 2 }
```

## 设计要点

- **事务**：`FatEditor.begin()` 把当前镜像流式复制到同卷临时文件，所有改动只
  作用于临时文件；`commit()` 先重写双 FAT、`fsync`，再 `os.replace` 原子替换，
  替换后立即重新全量校验。任何异常 `rollback()` 删除临时文件，原盘不动。
- **在线重排**：单备用簇置换算法，把所有已分配簇搬到数据区稠密前缀，每个簇
  只被复制常数次；目录头簇移动时同步修正其 `.`、子目录 `..` 以及目录项首簇。
- **锁**：每盘一把写优先读写锁。导出/读取可并发；写操作互斥并等待在途读者
  排空，因此并发导出永远看到同一个起始盘面，绝不会出现撕裂镜像。
- **有界内存**：解析只保留 FAT 与目录项元数据；导入、导出、簇搬移与文件读写
  全部按 64 KiB 块流式处理。
