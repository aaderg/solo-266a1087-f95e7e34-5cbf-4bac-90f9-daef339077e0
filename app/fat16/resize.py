"""Online FAT16 volume resize (grow / shrink) for bare disks and whole cards.

The operation runs inside the normal editor transaction: the whole container
is copied to a sibling temp file, every structural change is applied there, and
only a fully validated image is atomically published.  Cluster payloads move in
bounded chunks; no buffer ever scales with the disk length.

Shrinking migrates every allocated cluster that falls beyond the new cluster
limit into free clusters below it, so no file content is lost.  Growing (and
shrinking) a card's last partition also adjusts the card tail and the outer
extended-partition entry; a FAT16 volume that would collide with a following
partition is rejected with ``422`` and the original image stays untouched.
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from typing import BinaryIO, Optional

from . import geometry as G
from .editor import COPY_CHUNK, FatEditor
from .errors import FatError, ResizeError
from .parser import ParsedImage


@dataclass
class ResizePlan:
    target_sectors: int
    new_fat_sectors: int
    new_data_start_sector: int
    new_total_clusters: int
    new_max_cluster: int
    new_geometry: G.Geometry
    new_size_bytes: int
    card_size_bytes: int
    partition_sectors_offset: Optional[int]
    extended_sectors_offset: Optional[int]
    extended_sectors: Optional[int]
    shrink: bool


def _copy_span(raw: BinaryIO, src: int, dst: int, length: int) -> None:
    """Chunked memmove between arbitrary offsets of ``raw``."""
    if src == dst or length == 0:
        return
    if dst > src:
        remaining = length
        while remaining:
            step = min(COPY_CHUNK, remaining)
            remaining -= step
            raw.seek(src + remaining)
            buf = raw.read(step)
            if len(buf) != step:
                raise ResizeError(
                    f"short read relocating volume bytes at {src + remaining}",
                    offset=src + remaining,
                )
            raw.seek(dst + remaining)
            raw.write(buf)
    else:
        done = 0
        while done < length:
            step = min(COPY_CHUNK, length - done)
            raw.seek(src + done)
            buf = raw.read(step)
            if len(buf) != step:
                raise ResizeError(
                    f"short read relocating volume bytes at {src + done}",
                    offset=src + done,
                )
            raw.seek(dst + done)
            raw.write(buf)
            done += step


def _copy_cluster(raw: BinaryIO, src: int, dst: int, size: int) -> None:
    _copy_span(raw, src, dst, size)


def _make_geometry(boot: bytes) -> G.Geometry:
    try:
        return G.Geometry(boot)
    except FatError as exc:
        raise ResizeError(
            f"resized boot sector is invalid: {exc.detail}",
            offset=exc.offset, cluster=exc.cluster,
        )


def _next_occupied_lba(layout, part) -> Optional[int]:
    """First structural LBA *after* the FAT16 partition, if any.

    Only structures lying beyond the partition can be collided with.  The
    extended partition that contains a logical FAT16 volume is its container,
    so it is not an obstacle (its own extent is checked separately), but every
    other logical partition and every EBR is.
    """
    part_start = part.absolute_start()
    part_end = part.absolute_end()
    starts: list[int] = []
    for p in layout.partitions:
        if p is part:
            continue
        start = p.absolute_start()
        if start > part_start:
            starts.append(start)
    if layout.extended is not None:
        ext = layout.extended
        if ext.absolute_start() > part_start:
            starts.append(ext.absolute_start())
        elif ext.absolute_end() > part_end:
            # growing inside the extended partition stays legal while the
            # extended partition is extended along with it (checked later)
            pass
    for logical in layout.logical:
        if logical is part:
            continue
        if logical.absolute_start() > part_start:
            starts.append(logical.absolute_start())
    for e in layout.ebrs:
        if e.table_lba > part_start:
            starts.append(e.table_lba)
    return min(starts) if starts else None


def plan_resize(parsed: ParsedImage, target_sectors: int) -> ResizePlan:
    geo = parsed.geo
    bps = geo.bytes_per_sector
    reserved = geo.reserved_sectors
    num_fats = geo.num_fats
    root_sectors = geo.root_dir_sectors
    spc = geo.sectors_per_cluster
    if target_sectors <= geo.data_start_sector:
        raise ResizeError(
            f"target of {target_sectors} sectors leaves no data region",
            offset=G.BPB_TOT_SEC_16,
        )
    old_fat = geo.fat_size_sectors
    layout = G.layout_for_sectors(
        target_sectors, bps, spc, reserved, num_fats, geo.root_entries,
        fat_sectors_override=old_fat,
    )
    clusters = layout["total_clusters"]
    if clusters < G.FAT16_MIN_CLUSTERS:
        raise ResizeError(
            f"target volume would have {clusters} data clusters; FAT16 needs "
            f"at least {G.FAT16_MIN_CLUSTERS} (use a larger target)",
            cluster=G.FIRST_DATA_CLUSTER,
        )
    if clusters > G.FAT16_MAX_CLUSTERS:
        raise ResizeError(
            f"target volume would have {clusters} data clusters; FAT16 allows "
            f"at most {G.FAT16_MAX_CLUSTERS}",
            cluster=G.FIRST_DATA_CLUSTER,
        )
    new_fat = layout["fat_size_sectors"]

    # Rebuild the boot sector from the current one with new size fields.
    boot = bytearray(geo.boot)
    if new_fat > 0xFFFF:
        raise ResizeError("resized FAT does not fit the 16-bit FAT size field")
    struct.pack_into("<H", boot, G.BPB_FATSZ_16, new_fat)
    if target_sectors < 0x10000:
        struct.pack_into("<H", boot, G.BPB_TOT_SEC_16, target_sectors)
        struct.pack_into("<I", boot, G.BPB_TOT_SEC_32, 0)
    else:
        struct.pack_into("<H", boot, G.BPB_TOT_SEC_16, 0)
        struct.pack_into("<I", boot, G.BPB_TOT_SEC_32, target_sectors)
    new_geo = _make_geometry(bytes(boot))
    if new_geo.total_sectors != target_sectors:
        raise ResizeError("internal resize geometry mismatch")

    # ----- partition / card placement --------------------------------
    card = getattr(parsed, "card", None)
    partition_sectors_offset = None
    extended_sectors_offset = None
    extended_sectors = None
    card_size_bytes = target_sectors * bps
    if card is not None:
        part = card.fat_partition
        start_lba = part.absolute_start()
        new_end = start_lba + target_sectors
        partition_sectors_offset = part.entry_offset + 12
        next_lba = _next_occupied_lba(card, part)
        is_logical = part.index >= 4
        growing = new_end > part.absolute_end()
        if growing:
            if next_lba is not None and new_end > next_lba:
                raise ResizeError(
                    f"grown FAT16 partition would end at LBA {new_end}, "
                    f"overlapping the next structure at LBA {next_lba}",
                    offset=part.entry_offset + 12,
                )
            if is_logical and next_lba is None:
                # the FAT16 logical partition is the last one: extend the
                # outer extended partition along with it (the size field
                # lives in the MBR entry)
                extended_sectors_offset = card.extended.entry_offset + 12
                extended_sectors = max(
                    card.extended.sectors,
                    new_end - card.extended.absolute_start(),
                )
            # the card never shrinks while growing: only the tail beyond the
            # current end is appended for a last (possibly extended) partition
            card_size_bytes = max(card.size_bytes, new_end * bps)
            if extended_sectors_offset is not None:
                card_size_bytes = max(card_size_bytes, new_end * bps)
        else:
            if next_lba is None and new_end < part.absolute_end():
                # shrink the card tail together with the last partition
                card_size_bytes = new_end * bps
                if card.extended is not None:
                    extended_sectors_offset = card.extended.entry_offset + 12
                    extended_sectors = (
                        new_end - card.extended.absolute_start()
                    )
            else:
                card_size_bytes = card.size_bytes
        if extended_sectors_offset is not None:
            ext_start = card.extended.absolute_start()
            if new_end - ext_start < 1:
                raise ResizeError("resized partition would empty its extended "
                                  "partition", offset=part.entry_offset + 12)
        if card_size_bytes < max(
            G.BOOT_SECTOR_SIZE, (start_lba + 1) * bps,
        ):
            raise ResizeError("resized card would truncate its own MBR")

    return ResizePlan(
        target_sectors=target_sectors,
        new_fat_sectors=new_fat,
        new_data_start_sector=new_geo.data_start_sector,
        new_total_clusters=new_geo.total_clusters,
        new_max_cluster=new_geo.max_cluster,
        new_geometry=new_geo,
        new_size_bytes=target_sectors * bps,
        card_size_bytes=card_size_bytes,
        partition_sectors_offset=partition_sectors_offset,
        extended_sectors_offset=extended_sectors_offset,
        extended_sectors=extended_sectors,
        shrink=target_sectors < geo.total_sectors,
    )


def _migrate_high_clusters(editor: FatEditor, plan: ResizePlan) -> int:
    """Move every allocated cluster above the new limit into free space."""
    geo = editor.geo
    new_max = plan.new_max_cluster
    high = [
        c for c in range(new_max + 1, geo.max_cluster + 1)
        if editor.fat[c] not in (G.FAT_FREE, G.FAT_BAD)
    ]
    if not high:
        return 0
    free = [
        c for c in range(G.FIRST_DATA_CLUSTER, new_max + 1)
        if editor.fat[c] == G.FAT_FREE
    ]
    if len(free) < len(high):
        raise ResizeError(
            f"cannot shrink: {len(high)} allocated cluster(s) above the new "
            f"limit but only {len(free)} free cluster(s) below it",
            cluster=high[0],
        )
    for src, dst in zip(high, free):
        editor.move_cluster(src, dst)
    return len(high)


def _shift_volume(editor: FatEditor, plan: ResizePlan) -> None:
    """Relocate root directory + data clusters when the data start moves."""
    old_geo = editor.geo
    new_geo = plan.new_geometry
    if old_geo.data_start_byte == new_geo.data_start_byte:
        return
    raw = editor.raw
    base = editor.base
    bpc = old_geo.bytes_per_cluster
    if old_geo.bytes_per_cluster != new_geo.bytes_per_cluster:
        raise ResizeError("internal resize changed the cluster size")
    old_max = old_geo.max_cluster
    new_max = plan.new_max_cluster
    old_root = base + old_geo.root_dir_start_byte
    new_root = base + new_geo.root_dir_start_byte
    root_bytes = old_geo.root_dir_byte_size
    grow = new_geo.data_start_byte > old_geo.data_start_byte
    if grow:
        # later targets: copy payload backwards, highest cluster first
        for c in range(min(old_max, new_max), G.FIRST_DATA_CLUSTER - 1, -1):
            _copy_cluster(
                raw, base + old_geo.cluster_offset(c),
                base + new_geo.cluster_offset(c), bpc,
            )
        _copy_span(raw, old_root, new_root, root_bytes)
    else:
        _copy_span(raw, old_root, new_root, root_bytes)
        for c in range(G.FIRST_DATA_CLUSTER, min(old_max, new_max) + 1):
            _copy_cluster(
                raw, base + old_geo.cluster_offset(c),
                base + new_geo.cluster_offset(c), bpc,
            )


def _new_fat_entries(editor: FatEditor, new_max: int) -> list[int]:
    old = editor.fat
    out = [0] * (new_max + 1)
    for c in range(min(new_max, len(old) - 1) + 1):
        out[c] = old[c]
    # clusters beyond the old volume are free; a shrunk volume drops markers
    return out


def _apply(editor: FatEditor, plan: ResizePlan) -> dict:
    old_geo = editor.geo
    raw = editor.raw
    assert raw is not None
    # 1) make sure no referenced cluster will be cut off
    moved = _migrate_high_clusters(editor, plan)
    # 2) possibly extend the file before relocating payload into new space
    if plan.card_size_bytes > os.fstat(raw.fileno()).st_size:
        raw.truncate(plan.card_size_bytes)
    # 3) relocate root directory + cluster payloads
    _shift_volume(editor, plan)
    # 4) write the resized boot sector
    boot = bytearray(old_geo.boot)
    struct.pack_into("<H", boot, G.BPB_FATSZ_16, plan.new_fat_sectors)
    if plan.target_sectors < 0x10000:
        struct.pack_into("<H", boot, G.BPB_TOT_SEC_16, plan.target_sectors)
        struct.pack_into("<I", boot, G.BPB_TOT_SEC_32, 0)
    else:
        struct.pack_into("<H", boot, G.BPB_TOT_SEC_16, 0)
        struct.pack_into("<I", boot, G.BPB_TOT_SEC_32, plan.target_sectors)
    raw.seek(editor.base)
    raw.write(bytes(boot))
    # 5) publish new FAT state for editor.commit() to flush
    editor.fat = _new_fat_entries(editor, plan.new_max_cluster)
    editor.geo = plan.new_geometry
    # 6) partition table / card tail updates
    if plan.partition_sectors_offset is not None:
        raw.seek(plan.partition_sectors_offset)
        raw.write(struct.pack("<I", plan.target_sectors))
    if plan.extended_sectors_offset is not None:
        card = getattr(editor.parsed, "card", None)
        ext_start = card.extended.absolute_start()
        raw.seek(plan.extended_sectors_offset)
        raw.write(struct.pack(
            "<I", plan.extended_sectors if plan.extended_sectors is not None
            else plan.target_sectors + (
                card.fat_partition.absolute_start() - ext_start
            ),
        ))
    # 7) final container length (truncate happens only after data moved)
    final_size = (
        plan.card_size_bytes if plan.partition_sectors_offset is not None
        else plan.new_size_bytes
    )
    if os.fstat(raw.fileno()).st_size != final_size:
        raw.truncate(final_size)
    raw.flush()
    return {"clusters_migrated": moved}


def resize_disk(path: str, parsed: ParsedImage, target_sectors: int) -> dict:
    """Resize the FAT16 volume inside ``path`` and return before/after info."""
    plan = plan_resize(parsed, target_sectors)
    before_geo = parsed.geo
    before_stats = parsed.stats()
    editor = FatEditor(
        path, parsed,
        base=getattr(parsed, "base_offset", 0),
        validator=_validator_for(path),
    )
    editor.begin()
    migrated = 0
    try:
        info = _apply(editor, plan)
        migrated = info["clusters_migrated"]
        editor.commit()
    except Exception:
        editor.rollback()
        raise
    after_stats = editor.parsed.stats()
    result = {
        "before": dict(before_stats, total_sectors=before_geo.total_sectors,
                       size_bytes=before_geo.image_size),
        "after": dict(after_stats,
                      total_sectors=editor.parsed.geo.total_sectors,
                      size_bytes=editor.parsed.geo.image_size),
        "volume": {
            "offset": getattr(editor.parsed, "base_offset", 0),
            "total_sectors": editor.parsed.geo.total_sectors,
            "bytes_per_sector": editor.parsed.geo.bytes_per_sector,
            "bytes_per_cluster": editor.parsed.geo.bytes_per_cluster,
            "fat_size_sectors": editor.parsed.geo.fat_size_sectors,
            "clusters_migrated": migrated,
        },
    }
    card = getattr(editor.parsed, "card", None)
    if card is not None:
        result["card"] = card.summary()
        result["size"] = card.size_bytes
    else:
        result["size"] = editor.parsed.geo.image_size
    return result


def _validator_for(path: str):
    from .store import DiskStore
    return DiskStore._validator_for(path)
