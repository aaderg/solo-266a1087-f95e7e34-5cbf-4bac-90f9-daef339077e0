"""Whole-card (MBR + optional EBR logical chain) FAT16 support.

A card image is a 512-byte-sector disk that starts with a Master Boot Record
and carries exactly one FAT16 partition, either as a primary partition or as a
logical partition inside an extended partition (0x05/0x0F) whose EBR chain is
walked and validated.  The FAT16 payload itself is validated by the regular
:mod:`parser` after its partition window has been located.

Everything here streams: only the boot sectors and partition tables are read
into memory, so extra memory never grows with the card length.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import BinaryIO, Iterator, Optional

from . import geometry as G
from .errors import (
    BpbError,
    EbrChainError,
    FatError,
    MultipleFat16PartitionsError,
    NestedDiskError,
    NoFat16PartitionError,
    PartitionOverlapError,
    SignatureError,
)
from .io_util import Window
from .parser import ParsedImage, parse_image

CARD_TABLE_CHUNK = 4096  # sanity bound when scanning EBR chains


# ---------------------------------------------------------------------------
# Partition table structures
# ---------------------------------------------------------------------------
@dataclass
class PartitionEntry:
    """One 16-byte MBR/EBR partition record."""

    slot: int                     # table slot 0..3
    table_lba: int                # LBA of the sector holding this table
    index: int                    # global index, EBR logicals numbered 4+
    status: int
    ptype: int
    start_lba: int                # as stored in the entry (relative to table)
    sectors: int
    entry_offset: int             # absolute byte offset of the 16-byte record

    @property
    def is_empty(self) -> bool:
        return self.ptype == 0x00

    @property
    def is_extended(self) -> bool:
        return self.ptype in G.PART_TYPE_EXTENDED

    @property
    def is_fat16(self) -> bool:
        return self.ptype in G.PART_TYPE_FAT16

    def absolute_start(self) -> int:
        """Absolute LBA of the partition's first sector."""
        return self.table_lba + self.start_lba

    def absolute_end(self) -> int:
        """Absolute LBA one past the partition's last sector (exclusive)."""
        return self.absolute_start() + self.sectors


@dataclass
class CardLayout:
    """Validated whole-card geometry."""

    size_bytes: int
    bytes_per_sector: int
    mbr: PartitionEntry
    partitions: list[PartitionEntry]
    logical: list[PartitionEntry]
    ebrs: list[PartitionEntry]
    extended: Optional[PartitionEntry]
    fat_partition: PartitionEntry
    fat: ParsedImage
    fat_offset: int               # absolute byte offset of the FAT16 BPB
    scheme: str                   # "primary", "extended" or "bare-ebr"

    @property
    def size_sectors(self) -> int:
        return self.size_bytes // self.bytes_per_sector

    @property
    def partition_count(self) -> int:
        """Active partitions, counting the extended container itself."""
        return len(self.partitions) + (
            1 if self.extended is not None else 0
        )

    def summary(self) -> dict:
        parts = []
        for p in self.partitions:
            parts.append({
                "index": p.index,
                "type": f"0x{p.ptype:02X}",
                "start_lba": p.absolute_start(),
                "sectors": p.sectors,
                "fat16": p.is_fat16 or p is self.fat_partition,
                "logical": p.index >= 4,
            })
        return {
            "scheme": self.scheme,
            "bytes_per_sector": self.bytes_per_sector,
            "partition_count": self.partition_count,
            "extended_start_lba": (
                self.extended.absolute_start() if self.extended is not None
                else None
            ),
            "fat16_start_lba": self.fat_partition.absolute_start(),
            "fat16_sectors": self.fat_partition.sectors,
            "fat16_offset": self.fat_offset,
            "partitions": parts,
        }


# ---------------------------------------------------------------------------
# Raw table reading
# ---------------------------------------------------------------------------
def read_table_sector(f: BinaryIO, lba: int, bytes_per_sector: int) -> bytes:
    f.seek(lba * bytes_per_sector)
    raw = f.read(G.BOOT_SECTOR_SIZE)
    if len(raw) != G.BOOT_SECTOR_SIZE:
        raise EbrChainError(
            f"partition table sector at LBA {lba} extends past end of card",
            offset=lba * bytes_per_sector + len(raw),
        )
    if struct.unpack_from("<H", raw, G.MBR_SIGNATURE_OFF)[0] != 0xAA55:
        raise EbrChainError(
            f"partition table sector at LBA {lba} lacks the 0xAA55 signature",
            offset=lba * bytes_per_sector + G.MBR_SIGNATURE_OFF,
        )
    return raw


def parse_table(
    raw: bytes, table_lba: int, index_base: int, bytes_per_sector: int,
) -> list[PartitionEntry]:
    entries: list[PartitionEntry] = []
    for slot in range(G.MBR_PART_ENTRY_COUNT):
        off = G.MBR_PART_TABLE_OFF + slot * G.MBR_PART_ENTRY_SIZE
        status = raw[off]
        ptype = raw[off + 4]
        start = struct.unpack_from("<I", raw, off + 8)[0]
        sectors = struct.unpack_from("<I", raw, off + 12)[0]
        if status not in (G.PART_STATUS_BOOTABLE, G.PART_STATUS_INACTIVE):
            raise PartitionOverlapError(
                f"partition entry {index_base + slot} has invalid status "
                f"0x{status:02X}",
                offset=table_lba * bytes_per_sector + off,
            )
        entries.append(PartitionEntry(
            slot=slot,
            table_lba=table_lba,
            index=index_base + slot,
            status=status,
            ptype=ptype,
            start_lba=start,
            sectors=sectors,
            entry_offset=table_lba * bytes_per_sector + off,
        ))
    return entries


def _active(entries: list[PartitionEntry]) -> list[PartitionEntry]:
    return [e for e in entries if not e.is_empty]


def _check_extent(entry: PartitionEntry, size_sectors: int,
                  what: str = "partition") -> None:
    if entry.is_empty:
        return
    if entry.sectors == 0:
        raise PartitionOverlapError(
            f"{what} {entry.index} has zero length",
            offset=entry.entry_offset + 12,
        )
    if entry.start_lba == 0:
        raise PartitionOverlapError(
            f"{what} {entry.index} starts at LBA 0 (the MBR itself)",
            offset=entry.entry_offset + 8,
        )
    start = entry.absolute_start()
    end = entry.absolute_end()
    if start >= size_sectors:
        raise PartitionOverlapError(
            f"{what} {entry.index} starts at LBA {start} beyond the card "
            f"({size_sectors} sectors)",
            offset=entry.entry_offset + 8,
        )
    if end > size_sectors:
        raise PartitionOverlapError(
            f"{what} {entry.index} ends at LBA {end} beyond the card "
            f"({size_sectors} sectors)",
            offset=entry.entry_offset + 12,
        )


def walk_ebr_chain(
    f: BinaryIO, mbr_entries: list[PartitionEntry], size_sectors: int,
    bytes_per_sector: int,
) -> tuple[list[PartitionEntry], list[PartitionEntry], Optional[PartitionEntry]]:
    """Walk the extended-partition EBR chain and return (logicals, ebrs, ext)."""
    extended = next(
        (e for e in mbr_entries if e.is_extended), None,
    )
    if extended is None:
        return [], [], None

    if sum(1 for e in mbr_entries if e.is_extended) > 1:
        raise EbrChainError(
            "more than one extended partition in the MBR",
            offset=extended.entry_offset,
        )
    _check_extent(extended, size_sectors, "extended partition")
    ext_start = extended.absolute_start()
    ext_end = extended.absolute_end()

    logicals: list[PartitionEntry] = []
    ebrs: list[PartitionEntry] = []
    seen_ebr: set[int] = set()
    next_ebr = ext_start
    index = 4
    while True:
        if next_ebr in seen_ebr:
            raise EbrChainError(
                f"EBR chain loops back to LBA {next_ebr}",
                offset=next_ebr * bytes_per_sector,
            )
        if len(seen_ebr) > CARD_TABLE_CHUNK:
            raise EbrChainError("EBR chain is unreasonably long")
        seen_ebr.add(next_ebr)
        if not (ext_start <= next_ebr < ext_end):
            raise EbrChainError(
                f"EBR at LBA {next_ebr} lies outside the extended partition "
                f"[{ext_start}, {ext_end})",
                offset=next_ebr * bytes_per_sector,
            )
        raw = read_table_sector(f, next_ebr, bytes_per_sector)
        entries = parse_table(raw, next_ebr, index, bytes_per_sector)
        ebrs.append(PartitionEntry(
            slot=0, table_lba=next_ebr, index=-1, status=0, ptype=0x00,
            start_lba=next_ebr, sectors=0,
            entry_offset=next_ebr * bytes_per_sector,
        ))
        logical = entries[0]
        link = entries[1]
        for stray in entries[2:]:
            if not stray.is_empty:
                raise EbrChainError(
                    f"EBR at LBA {next_ebr} has a non-empty third/fourth "
                    "partition entry",
                    offset=stray.entry_offset,
                )
        if logical.is_empty and not link.is_empty:
            raise EbrChainError(
                f"EBR at LBA {next_ebr} links to another EBR but defines no "
                "logical partition",
                offset=link.entry_offset,
            )
        if not logical.is_empty:
            if logical.is_extended:
                raise EbrChainError(
                    f"EBR at LBA {next_ebr} logical entry is itself extended",
                    offset=logical.entry_offset,
                )
            if logical.ptype not in G.PART_TYPE_FAT16:
                # A non-FAT16 logical partition is legal and preserved; it is
                # still required to stay inside the extended partition.
                pass
            absolute = next_ebr + logical.start_lba
            if logical.start_lba == 0:
                raise EbrChainError(
                    f"EBR at LBA {next_ebr} defines a zero offset logical "
                    "partition (would overlap its own EBR)",
                    offset=logical.entry_offset + 8,
                )
            if absolute + logical.sectors > ext_end:
                raise EbrChainError(
                    f"logical partition {index} at LBA {absolute} ends outside "
                    f"the extended partition (end {ext_end})",
                    offset=logical.entry_offset + 12,
                )
            logical.table_lba = next_ebr
            logical.index = index
            logicals.append(logical)
            index += 1
        if link.is_empty:
            break
        if not link.is_extended:
            raise EbrChainError(
                f"EBR at LBA {next_ebr} link entry type 0x{link.ptype:02X} is "
                "not an extended partition type",
                offset=link.entry_offset,
            )
        if link.start_lba == 0:
            raise EbrChainError(
                f"EBR at LBA {next_ebr} link has zero relative offset (loop)",
                offset=link.entry_offset + 8,
            )
        next_ebr = ext_start + link.start_lba
        if next_ebr <= ebrs[-1].table_lba:
            raise EbrChainError(
                f"EBR chain at LBA {next_ebr} does not advance forward",
                offset=link.entry_offset + 8,
            )
    if not logicals:
        raise EbrChainError(
            "extended partition contains no logical partitions",
            offset=extended.entry_offset,
        )
    return logicals, ebrs, extended


# ---------------------------------------------------------------------------
# Card validation
# ---------------------------------------------------------------------------
def looks_like_partition_table(boot: bytes, limit: int) -> bool:
    """True when ``boot`` starts a nested MBR/EBR-style partition table.

    Used to reject a whole disk image smuggled inside a non-FAT16 partition.
    """
    if len(boot) < G.BOOT_SECTOR_SIZE:
        return False
    if struct.unpack_from("<H", boot, G.MBR_SIGNATURE_OFF)[0] != 0xAA55:
        return False
    if is_fat16_boot(boot):
        return False
    for slot in range(G.MBR_PART_ENTRY_COUNT):
        off = G.MBR_PART_TABLE_OFF + slot * G.MBR_PART_ENTRY_SIZE
        status = boot[off]
        ptype = boot[off + 4]
        start = struct.unpack_from("<I", boot, off + 8)[0]
        sectors = struct.unpack_from("<I", boot, off + 12)[0]
        if status not in (G.PART_STATUS_BOOTABLE, G.PART_STATUS_INACTIVE):
            continue
        if ptype == 0x00 or sectors == 0:
            continue
        if start + sectors <= limit:
            return True
    return False


def is_fat16_boot(boot: bytes) -> bool:
    if len(boot) < G.BOOT_SECTOR_SIZE:
        return False
    if struct.unpack_from("<H", boot, G.BOOT_SIGNATURE_OFF)[0] != 0xAA55:
        return False
    fs_type = boot[G.BS_FIL_SYS_TYPE:G.BS_FIL_SYS_TYPE + 8].rstrip(b" ")
    return fs_type == b"FAT16"


def _probe_fat16(
    f: BinaryIO, offset: int, size_bytes: int,
    part: Optional[PartitionEntry] = None,
) -> ParsedImage:
    """Parse the FAT16 volume at ``offset``; errors are rebased to the card."""
    f.seek(offset)
    boot = f.read(G.BOOT_SECTOR_SIZE)
    if len(boot) < G.BOOT_SECTOR_SIZE:
        raise BpbError(
            f"partition at byte {offset} is too short to hold a boot sector",
            offset=offset + len(boot),
            code="truncated_image",
        )
    try:
        geo = G.Geometry(boot)
    except FatError as exc:
        if exc.offset is not None:
            exc.offset += offset
        raise
    part_end = part.absolute_end() * G.CARD_SECTOR_SIZE if part is not None else None
    if offset + geo.image_size > size_bytes or (
        part_end is not None and offset + geo.image_size > part_end
    ):
        raise BpbError(
            f"FAT16 volume at byte {offset} describes {geo.image_size} bytes "
            f"but its partition/card ends after "
            f"{min(size_bytes, part_end or size_bytes) - offset}",
            offset=min(size_bytes, part_end or size_bytes),
            code="truncated_image",
        )
    try:
        parsed = parse_image(Window(f, offset, geo.image_size), geo.image_size)
    except FatError as exc:
        # Volume-relative byte offsets are reported as whole-card offsets.
        if exc.offset is not None:
            exc.offset += offset
        raise
    parsed.base_offset = offset
    return parsed


def find_fat16_candidates(
    f: BinaryIO, size_bytes: int, partitions: list[PartitionEntry],
) -> list[PartitionEntry]:
    """Partitions whose first sector really is a FAT16 boot sector.

    Partition type bytes are only a hint: an entry typed 0x83 that starts with
    a valid FAT16 boot sector still counts as a FAT16 volume (and a typed 0x06
    entry whose boot sector is not FAT16 does not). This closes the door on
    embedded/second file systems hiding behind a non-FAT16 type byte.
    """
    candidates: list[PartitionEntry] = []
    for p in partitions:
        off = p.absolute_start() * G.CARD_SECTOR_SIZE
        if off + G.BOOT_SECTOR_SIZE > size_bytes:
            if p.is_fat16:
                candidates.append(p)
            continue
        f.seek(off)
        head = f.read(G.BOOT_SECTOR_SIZE)
        if is_fat16_boot(head):
            candidates.append(p)
        elif p.is_fat16:
            # typed FAT16 but the boot sector is broken: surface the precise
            # BPB/signature error instead of silently skipping the partition
            candidates.append(p)
    return candidates


def locate_fat16(
    f: BinaryIO, size_bytes: int,
    partitions: list[PartitionEntry],
    fat_offset_override: Optional[int] = None,
) -> tuple[PartitionEntry, ParsedImage, int]:
    """Find and validate the single FAT16 volume among ``partitions``."""
    candidates = find_fat16_candidates(f, size_bytes, partitions)
    if len(candidates) > 1:
        raise MultipleFat16PartitionsError(
            f"card carries {len(candidates)} FAT16 volumes; exactly one is "
            "supported",
            offset=candidates[1].entry_offset,
        )
    if not candidates:
        raise NoFat16PartitionError(
            "no FAT16 partition (type 0x04/0x06/0x0E) found on the card",
            offset=G.MBR_PART_TABLE_OFF,
        )
    part = candidates[0]
    offset = part.absolute_start() * G.CARD_SECTOR_SIZE
    # Structural sanity of the window before touching the FAT16 payload.
    if offset + G.BOOT_SECTOR_SIZE > size_bytes:
        raise PartitionOverlapError(
            f"FAT16 partition starts at byte {offset} beyond the card",
            offset=offset,
        )
    parsed = _probe_fat16(f, offset, size_bytes, part)
    return part, parsed, offset


def parse_card(f: BinaryIO, size_bytes: int) -> CardLayout:
    """Parse and validate a whole-card image.

    The MBR must carry a valid 0xAA55 signature.  Partitions must not overlap
    or run past the end of the card; an extended partition's EBR chain must be
    loop-free, forward-advancing, in-bounds and hold no stray entries.  Exactly
    one FAT16 volume is required and it is validated in full.
    """
    if size_bytes < G.BOOT_SECTOR_SIZE:
        raise SignatureError(
            "card is too short to hold an MBR (512 bytes)",
            offset=size_bytes,
        )
    f.seek(0)
    mbr_raw = f.read(G.BOOT_SECTOR_SIZE)
    if struct.unpack_from("<H", mbr_raw, G.MBR_SIGNATURE_OFF)[0] != 0xAA55:
        raise SignatureError(
            "missing 0xAA55 MBR signature",
            offset=G.MBR_SIGNATURE_OFF,
        )
    bps = G.CARD_SECTOR_SIZE
    if size_bytes % bps != 0:
        raise PartitionOverlapError(
            f"card size {size_bytes} is not a multiple of {bps} bytes",
            offset=size_bytes,
        )
    size_sectors = size_bytes // bps
    mbr_entries = parse_table(mbr_raw, 0, 0, bps)
    active = _active(mbr_entries)

    for p in active:
        _check_extent(p, size_sectors)

    for i in range(len(active)):
        for j in range(i + 1, len(active)):
            a, b = active[i], active[j]
            if a.is_extended or b.is_extended:
                continue
            if a.absolute_start() < b.absolute_end() and (
                b.absolute_start() < a.absolute_end()
            ):
                raise PartitionOverlapError(
                    f"primary partitions {a.index} and {b.index} overlap "
                    f"({a.absolute_start()}..{a.absolute_end()} vs "
                    f"{b.absolute_start()}..{b.absolute_end()})",
                    offset=b.entry_offset,
                )

    logicals, ebrs, extended = walk_ebr_chain(
        f, mbr_entries, size_sectors, bps,
    )
    if extended is not None:
        for logical in logicals:
            if logical.absolute_start() < extended.absolute_start() or (
                logical.absolute_end() > extended.absolute_end()
            ):
                raise EbrChainError(
                    f"logical partition {logical.index} escapes the extended "
                    "partition",
                    offset=logical.entry_offset,
                )

    # Overlap between primaries and logicals (extended itself is their home).
    primaries = [
        e for e in active if not e.is_extended
    ]
    if extended is not None:
        for p in primaries:
            if p.absolute_start() < extended.absolute_end() and (
                extended.absolute_start() < p.absolute_end()
            ):
                raise PartitionOverlapError(
                    f"primary partition {p.index} overlaps the extended "
                    f"partition {extended.index}",
                    offset=p.entry_offset,
                )
    for p in primaries:
        for logical in logicals:
            if p.absolute_start() < logical.absolute_end() and (
                logical.absolute_start() < p.absolute_end()
            ):
                raise PartitionOverlapError(
                    f"primary partition {p.index} overlaps logical partition "
                    f"{logical.index}",
                    offset=p.entry_offset,
                )

    all_partitions = [e for e in active if not e.is_extended] + logicals
    part, fat, fat_offset = locate_fat16(f, size_bytes, all_partitions)

    # No other partition may smuggle a whole disk image inside it.
    for p in all_partitions:
        if p is part:
            continue
        off = p.absolute_start() * bps
        f.seek(off)
        head = f.read(G.BOOT_SECTOR_SIZE)
        if looks_like_partition_table(head, p.sectors):
            raise NestedDiskError(
                f"partition {p.index} (type 0x{p.ptype:02X}) contains a nested "
                f"partition table at byte {off}; embedded disks are not "
                "supported",
                offset=off + G.MBR_PART_TABLE_OFF,
            )

    if extended is not None:
        scheme = "extended"
        all_partitions = primaries + logicals
    else:
        scheme = "primary"
    layout = CardLayout(
        size_bytes=size_bytes,
        bytes_per_sector=bps,
        mbr=mbr_entries[0] if mbr_entries else part,
        partitions=all_partitions,
        logical=logicals,
        ebrs=ebrs,
        extended=extended,
        fat_partition=part,
        fat=fat,
        fat_offset=fat_offset,
        scheme=scheme,
    )
    return layout


# ---------------------------------------------------------------------------
# Streaming export
# ---------------------------------------------------------------------------
def iter_card_chunks(
    f: BinaryIO, size: int, skip: list[tuple[int, int]],
    chunk_size: int,
) -> Iterator[bytes]:
    """Yield the whole card except the byte ranges in ``skip``.

    ``skip`` must be sorted and non-overlapping; used to stream unchanged
    prefix/gap/suffix regions around rewritten partition tables.
    """
    pos = 0
    for start, end in skip:
        while pos < start:
            step = min(chunk_size, start - pos)
            buf = f.read(step)
            if not buf:
                raise FatError("unexpected end of card during export",
                               offset=pos)
            yield buf
            pos += len(buf)
        pos = max(pos, end)
    while pos < size:
        buf = f.read(min(chunk_size, size - pos))
        if not buf:
            raise FatError("unexpected end of card during export", offset=pos)
        yield buf
        pos += len(buf)
