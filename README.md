# FAT16 校验与连续簇重排 HTTP API

一个**零第三方依赖**（仅 Python 3.11 标准库）的 FAT16 镜像校验、在线碎片重排、
在线调容与文件管理 HTTP 服务。支持 512 字节扇区、双 FAT、纯 8.3 目录项的
FAT16 镜像，既接受定长**裸盘**，也接受**整卡镜像**（MBR + 可选 0x05/0x0F EBR
逻辑分区链 + 唯一 FAT16 引导区）。所有磁盘持久化在可挂载的卷上，写操作走临时
文件 + 原子替换，崩溃只暴露完整「前态」或「后态」。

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
- **整卡镜像**：解析 512 字节扇区 MBR 与 0x05/0x0F 扩展分区的 EBR 逻辑分区链，
  定位并全量校验其中唯一的 0x04/0x06/0x0E FAT16 卷。导入后原查询/文件读写/
  重排/导出直接作用于该卷；导出保持 MBR、非 FAT16 分区、引导码与未动间隙不变。
  缺 0xAA55、坏引导标、EBR 越界/成环/多余项、分区重叠/截断、多 FAT16 卷或
  分区内嵌盘均以整卡偏移或簇号返回 `422`，原盘不变。
- **在线调容**：裸盘与整卡通用的 FAT16 卷扩缩（`POST /disks/{name}/resize`）。
  缩容自动把超出新簇上限的已占簇迁入低区空闲簇，空间不足报 `422`；整卡调容
  同步分区表项，末分区还同步卡尾与外层扩展分区项。
- **有界内存**：只缓存 FAT（FAT16 上限约 128 KiB）与目录元数据，簇载荷一律
  以 64 KiB 定长块流式搬运，额外内存峰值不随镜像字节长度（含整卡长度）增长。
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
    card.py        # 整卡 MBR/EBR 分区表解析与 FAT16 卷定位
    resize.py      # FAT16 卷在线扩缩（裸盘/整卡通用）
    io_util.py     # 卷内偏移的 Window 适配器
    errors.py      # 带偏移/簇号的结构化错误
    http_api.py    # 纯标准库 HTTP API
  main.py          # 服务入口
scripts/
  make_samples.py  # 生成合法/坏裸盘与合法/坏整卡样本
samples/           # 随仓库发布的样本镜像 + manifest.json
tests/             # 76 个单元/集成/可靠性测试（unittest）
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
# 产出 valid-fragmented/valid-small、bad-01..bad-13 裸盘，以及
# valid-card-primary/extended/gap/small、bad-card-01..bad-card-11 整卡样本，
# 并写 manifest.json（含每个镜像的 sha256、统计与校验错误码）。
```

## 运行测试

```bash
./run_tests.sh        # 重新生成样本并运行全部 76 个测试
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
| GET | `/disks/{name}` | 几何 + 簇统计（整卡含 `card` 与 `volume_offset`） |
| GET | `/disks/{name}/stats` | 总/空闲/坏簇、最大连续空闲簇 |
| GET | `/disks/{name}/tree` | 纯 8.3 文件树 |
| GET | `/disks/{name}/sha256` | 整盘 SHA-256（流式） |
| GET | `/disks/{name}/export` | 流式整盘导出（持读锁锁定盘面） |
| POST | `/disks/{name}/compact` | 在线把所有簇搬到数据区连续前缀 |
| POST | `/disks/{name}/resize?sectors=N` | FAT16 卷在线扩缩（裸盘/整卡通用） |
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
- **整卡透明**：`FatEditor` 通过 `Window` 把卷内偏移映射到整卡文件，所有编辑
  代码对裸盘与整卡完全一致；MBR/EBR/间隙从不被写，导出天然逐字节保真。
- **有界内存**：解析只保留 FAT 与目录项元数据；导入、导出、簇搬移、调容与文件
  读写全部按 64 KiB 块流式处理。
