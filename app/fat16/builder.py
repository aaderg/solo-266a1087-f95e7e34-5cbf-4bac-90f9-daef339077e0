"""Minimal FAT16 image builder used to create valid disks and corruption samples.

The builder keeps the whole sample image in a ``bytearray`` (sample images are
only a few MiB). It exposes low-level patching helpers so the sample generator
can create every kind of structural corruption the validator must reject.
"""

from __future__ import annotations

import struct
import time
from typing import Optional

from . import geometry as G
from .errors import AllocationError, NameError
from .geometry import (
    ATTR_ARCHIVE,
    ATTR_DIRECTORY,
    ATTR_VOLUME_ID,
    DIR_ATTR,
    DIR_FILE_SIZE,
    DIR_FST_CLUS_LO,
    DIR_NAME,
    DIR_WRT_DATE,
    DIR_WRT_TIME,
    DIR_ENTRY_SIZE,
    FAT_BAD,
    FAT_EOC,
    FAT_FREE,
    FIRST_DATA_CLUSTER,
)


def fat16_fat_size(total_sectors: int, sec_per_clus: int, reserved: int,
                   num_fats: int, root_entries: int, bytes_per_sec: int) -> int:
    """Compute FAT size in sectors for a FAT16 volume (2-byte FAT entries).

    With ``data_sec = total - reserved - rootdir - num_fats*fat`` and
    ``clusters = data_sec / sec_per_clus``, the FAT must hold ``clusters + 2``
    two-byte entries. Solving in whole-sector units gives::

        fat = ceil((total - reserved - rootdir) /
                   (num_fats + (bytes_per_sec / 2) * sec_per_clus))
    """
    root_dir_sectors = (
        (root_entries * DIR_ENTRY_SIZE + bytes_per_sec - 1) // bytes_per_sec
    )
    numerator = total_sectors - reserved - root_dir_sectors
    denominator = num_fats + (bytes_per_sec // 2) * sec_per_clus
    return max(1, (numerator + denominator - 1) // denominator)


class ImageBuilder:
    def __init__(
        self,
        total_sectors: int = 8192,
        bytes_per_sector: int = 512,
        sectors_per_cluster: int = 4,
        root_entries: int = 512,
        media: int = 0xF8,
        volume_label: str = "FAT16DISK",
    ):
        self.bps = bytes_per_sector
        self.spc = sectors_per_cluster
        self.root_entries = root_entries
        self.media = media
        self.reserved = 1
        self.num_fats = 2
        self.fat_sectors = fat16_fat_size(
            total_sectors, sectors_per_cluster, self.reserved, self.num_fats,
            root_entries, bytes_per_sector,
        )
        self.total_sectors = total_sectors
        self.root_dir_sectors = (
            (root_entries * DIR_ENTRY_SIZE + bytes_per_sector - 1) // bytes_per_sector
        )
        self.data_start_sector = (
            self.reserved + self.num_fats * self.fat_sectors + self.root_dir_sectors
        )
        self.data_start_byte = self.data_start_sector * bytes_per_sector
        self.bpc = bytes_per_sector * sectors_per_cluster
        data_sectors = total_sectors - self.data_start_sector
        self.total_clusters = data_sectors // sectors_per_cluster
        self.max_cluster = FIRST_DATA_CLUSTER + self.total_clusters - 1
        self.image_size = total_sectors * bytes_per_sector
        self.volume_label = volume_label

        self.image = bytearray(self.image_size)
        self.fat = [FAT_FREE] * (self.max_cluster + 1)
        self.root_listing: list[dict] = []
        self.dir_listings: dict[int, list[dict]] = {}
        self.dir_parents: dict[int, int] = {}
        # Fixed DOS timestamp (2026-12-09 22:45:12 UTC, the timestamp the
        # shipped samples were produced with) keeps regeneration byte-for-byte
        # stable and identical to the published sample images.
        self._now = self._dos_datetime(1796856312)

    # ------------------------------------------------------------------
    @staticmethod
    def _dos_datetime(epoch: Optional[float] = None) -> tuple[int, int]:
        t = time.gmtime(epoch if epoch is not None else time.time())
        dos_time = ((t.tm_hour & 31) << 11) | ((t.tm_min & 63) << 5) | (
            (t.tm_sec // 2) & 31
        )
        dos_date = (((t.tm_year - 1980) & 127) << 9) | (
            (t.tm_mon & 15) << 5
        ) | (t.tm_mday & 31)
        return dos_time, dos_date

    # ------------------------------------------------------------------
    # Cluster allocation
    # ------------------------------------------------------------------
    def allocate_contiguous(self, count: int) -> list[int]:
        """Allocate ``count`` contiguous free clusters (first-fit)."""
        if count <= 0:
            return []
        run: list[int] = []
        best: Optional[list[int]] = None
        start = FIRST_DATA_CLUSTER
        for c in range(FIRST_DATA_CLUSTER, self.max_cluster + 1):
            if self.fat[c] == FAT_FREE:
                if not run:
                    start = c
                run.append(c)
                if len(run) == count:
                    best = list(range(start, start + count))
                    break
            else:
                run = []
        if best is None:
            raise AllocationError(
                f"no contiguous run of {count} free clusters available",
            )
        for i, c in enumerate(best):
            self.fat[c] = best[i + 1] if i + 1 < len(best) else FAT_EOC
        return best

    def allocate_fragmented(self, count: int) -> list[int]:
        """Allocate ``count`` individual clusters, chaining them in order."""
        chosen = [
            c for c in range(FIRST_DATA_CLUSTER, self.max_cluster + 1)
            if self.fat[c] == FAT_FREE
        ][:count]
        if len(chosen) < count:
            raise AllocationError(f"not enough free clusters for {count} clusters")
        for i, c in enumerate(chosen):
            self.fat[c] = chosen[i + 1] if i + 1 < len(chosen) else FAT_EOC
        return chosen

    def allocate_spaced(self, count: int) -> list[int]:
        """Allocate ``count`` clusters spread evenly across the free region.

        Guarantees at least one non-adjacent jump when enough free clusters
        exist, producing a genuinely fragmented chain on purpose.
        """
        free = [
            c for c in range(FIRST_DATA_CLUSTER, self.max_cluster + 1)
            if self.fat[c] == FAT_FREE
        ]
        if len(free) < count:
            raise AllocationError(f"not enough free clusters for {count} clusters")
        step = max(2, len(free) // count)
        chosen = [free[min(i * step, len(free) - 1)] for i in range(count)]
        # de-duplicate while preserving order, backfill from unused free slots
        seen = set()
        unique: list[int] = []
        for c in chosen:
            if c not in seen:
                seen.add(c)
                unique.append(c)
        for c in free:
            if len(unique) == count:
                break
            if c not in seen:
                seen.add(c)
                unique.append(c)
        for i, c in enumerate(unique):
            self.fat[c] = unique[i + 1] if i + 1 < len(unique) else FAT_EOC
        return unique

    def free_chain(self, head: int) -> list[int]:
        freed: list[int] = []
        cur = head
        seen: set[int] = set()
        while FIRST_DATA_CLUSTER <= cur <= self.max_cluster and cur not in seen:
            seen.add(cur)
            nxt = self.fat[cur]
            self.fat[cur] = FAT_FREE
            freed.append(cur)
            if nxt >= G.FAT_EOC_MIN:
                break
            cur = nxt
        return freed

    def cluster_offset(self, cluster: int) -> int:
        return self.data_start_byte + (cluster - FIRST_DATA_CLUSTER) * self.bpc

    # ------------------------------------------------------------------
    # Directory tree construction
    # ------------------------------------------------------------------
    def add_file(self, name11: bytes, data: bytes, parent_head: int = 0,
                 fragment: bool = False) -> int:
        n_clusters = max(1, (len(data) + self.bpc - 1) // self.bpc) if data else 0
        if n_clusters == 0:
            chain: list[int] = []
        elif fragment:
            chain = self.allocate_fragmented(n_clusters)
        else:
            chain = self.allocate_contiguous(n_clusters)
        head = chain[0] if chain else 0
        if chain:
            self._write_chain_data(chain, data)
        listing = (
            self.root_listing if parent_head == 0
            else self.dir_listings[parent_head]
        )
        listing.append({
            "name": name11, "attr": ATTR_ARCHIVE, "head": head,
            "size": len(data),
        })
        return head

    def add_directory(self, name11: bytes, parent_head: int = 0) -> int:
        head = self.allocate_contiguous(1)[0]
        self.dir_listings[head] = []
        self.dir_parents[head] = parent_head
        listing = (
            self.root_listing if parent_head == 0
            else self.dir_listings[parent_head]
        )
        listing.append({
            "name": name11, "attr": ATTR_DIRECTORY, "head": head, "size": 0,
        })
        return head

    def _write_chain_data(self, chain: list[int], data: bytes) -> None:
        for i, cluster in enumerate(chain):
            chunk = data[i * self.bpc:(i + 1) * self.bpc]
            off = self.cluster_offset(cluster)
            self.image[off:off + len(chunk)] = chunk

    def remove_listing(self, name11: bytes, parent_head: int = 0) -> Optional[dict]:
        listing = (
            self.root_listing if parent_head == 0
            else self.dir_listings[parent_head]
        )
        for i, item in enumerate(listing):
            if item["name"] == name11:
                return listing.pop(i)
        return None

    # ------------------------------------------------------------------
    # Low level patching for corruption samples
    # ------------------------------------------------------------------
    def patch(self, offset: int, data: bytes) -> None:
        self.image[offset:offset + len(data)] = data

    def patch_word(self, offset: int, value: int) -> None:
        struct.pack_into("<H", self.image, offset, value)

    def set_fat(self, cluster: int, value: int) -> None:
        self.fat[cluster] = value

    def mark_bad(self, cluster: int) -> None:
        self.fat[cluster] = FAT_BAD

    def patch_dir_entry_field(self, entry_offset: int, field: int,
                              value: int, width: int = 2) -> None:
        if width == 2:
            struct.pack_into("<H", self.image, entry_offset + field, value)
        else:
            struct.pack_into("<I", self.image, entry_offset + field, value)

    # ------------------------------------------------------------------
    # Final image assembly
    # ------------------------------------------------------------------
    def _entry_bytes(self, item: dict) -> bytes:
        name = item["name"]
        if len(name) != 11:
            raise NameError(
                f"directory entry name field must be exactly 11 bytes, got "
                f"{len(name)}: {name!r}",
            )
        raw = bytearray(DIR_ENTRY_SIZE)
        raw[DIR_NAME:DIR_NAME + 11] = name
        raw[DIR_ATTR] = item["attr"]
        struct.pack_into("<H", raw, DIR_WRT_TIME, self._now[0])
        struct.pack_into("<H", raw, DIR_WRT_DATE, self._now[1])
        struct.pack_into("<H", raw, DIR_FST_CLUS_LO, item.get("head", 0))
        struct.pack_into("<I", raw, DIR_FILE_SIZE, item.get("size", 0))
        return bytes(raw)

    def _dot_entries(self, head: int, parent_head: int) -> bytes:
        dot = bytearray(DIR_ENTRY_SIZE)
        dot[DIR_NAME:DIR_NAME + 11] = b".          "
        dot[DIR_ATTR] = ATTR_DIRECTORY
        struct.pack_into("<H", dot, DIR_FST_CLUS_LO, head)
        dotdot = bytearray(DIR_ENTRY_SIZE)
        dotdot[DIR_NAME:DIR_NAME + 11] = b"..         "
        dotdot[DIR_ATTR] = ATTR_DIRECTORY
        struct.pack_into("<H", dotdot, DIR_FST_CLUS_LO, parent_head)
        return bytes(dot) + bytes(dotdot)

    def build(self) -> bytes:
        image = self.image
        # --- boot sector -------------------------------------------------
        struct.pack_into("<3s", image, G.BS_JMP_BOOT, b"\xEB\x3C\x90")
        struct.pack_into("<8s", image, G.BS_OEM_NAME, b"FAT16API")
        struct.pack_into("<H", image, G.BPB_BYTES_PER_SEC, self.bps)
        image[G.BPB_SEC_PER_CLUS] = self.spc
        struct.pack_into("<H", image, G.BPB_RSVD_SEC_CNT, self.reserved)
        image[G.BPB_NUM_FATS] = self.num_fats
        struct.pack_into("<H", image, G.BPB_ROOT_ENT_CNT, self.root_entries)
        struct.pack_into("<H", image, G.BPB_TOT_SEC_16, self.total_sectors)
        image[G.BPB_MEDIA] = self.media
        struct.pack_into("<H", image, G.BPB_FATSZ_16, self.fat_sectors)
        struct.pack_into("<H", image, G.BPB_SEC_PER_TRK, 32)
        struct.pack_into("<H", image, G.BPB_NUM_HEADS, 64)
        struct.pack_into("<I", image, G.BPB_HIDD_SEC, 0)
        struct.pack_into("<I", image, G.BPB_TOT_SEC_32, 0)
        image[G.BS_DRV_NUM] = 0x80
        image[G.BS_BOOT_SIG] = 0x29
        struct.pack_into("<I", image, G.BS_VOL_ID, 0x12345678)
        lab = self.volume_label.upper().ljust(11)[:11].encode("ascii")
        image[G.BS_VOL_LAB:G.BS_VOL_LAB + 11] = lab
        image[G.BS_FIL_SYS_TYPE:G.BS_FIL_SYS_TYPE + 8] = b"FAT16   "
        struct.pack_into("<H", image, G.BOOT_SIGNATURE_OFF, 0xAA55)

        # --- FATs --------------------------------------------------------
        self.fat[0] = (0xFF00 | self.media) & 0xFFFF
        self.fat[1] = FAT_EOC
        fat_bytes = self.fat_sectors * self.bps
        fat_raw = bytearray(fat_bytes)
        for i, value in enumerate(self.fat[:fat_bytes // 2]):
            struct.pack_into("<H", fat_raw, i * 2, value)
        for idx in range(self.num_fats):
            off = (self.reserved + idx * self.fat_sectors) * self.bps
            image[off:off + fat_bytes] = fat_raw

        # --- root directory ----------------------------------------------
        root_off = (
            self.reserved + self.num_fats * self.fat_sectors
        ) * self.bps
        root_bytes = bytearray()
        label = bytearray(DIR_ENTRY_SIZE)
        label[DIR_NAME:DIR_NAME + 11] = lab
        label[DIR_ATTR] = ATTR_VOLUME_ID
        root_bytes += bytes(label)
        for item in self.root_listing:
            root_bytes += self._entry_bytes(item)
        root_bytes += b"\x00" * DIR_ENTRY_SIZE
        if len(root_bytes) > self.root_entries * DIR_ENTRY_SIZE:
            raise NameError("root directory overflow")
        image[root_off:root_off + len(root_bytes)] = root_bytes

        # --- subdirectories ----------------------------------------------
        for head, items in self.dir_listings.items():
            parent_head = self.dir_parents.get(head, 0)
            off = self.cluster_offset(head)
            body = self._dot_entries(head, parent_head)
            for item in items:
                body += self._entry_bytes(item)
            body += b"\x00" * DIR_ENTRY_SIZE
            if len(body) > self.bpc:
                raise NameError(f"subdirectory at cluster {head} overflows one cluster")
            image[off:off + len(body)] = body

        return bytes(image)


# ---------------------------------------------------------------------------
# Whole-card builder (MBR + optional EBR chain + one FAT16 partition)
# ---------------------------------------------------------------------------
MBR_RESERVED_SECTORS = 2048  # conventional 1 MiB alignment before partition 1


class CardBuilder:
    """Assemble a 512-byte-sector card image around FAT16 partitions.

    ``layout`` controls where things live; every offset is a 512-byte LBA.  The
    builder allocates scratch `bytearray` chunks lazily, so only the sample
    generator (a few MiB) ever holds the whole image.
    """

    def __init__(
        self,
        size_sectors: int,
        fat_total_sectors: int = 16384,
        fat_bytes_per_sector: int = 512,
        fat_sectors_per_cluster: int = 2,
        fat_root_entries: int = 512,
        fat_index: int = 0,
        mbr_first_lba: int = MBR_RESERVED_SECTORS,
        mbr_scheme: str = "primary",
        ebr_logical_count: int = 1,
        logical_gap_sectors: int = 2048,
        extended_slack_sectors: int = 2048,
        extra_primary_type: int | None = None,
        extra_primary_sectors: int = 4096,
        extra_primary_first_lba: int | None = None,
        bootable_index: int = 0,
        volume_label: str = "CARD16",
        seed: str = "card",
    ):
        self.card_sectors = size_sectors
        self.bps = G.CARD_SECTOR_SIZE
        self.fat_total = fat_total_sectors
        self.fat_bps = fat_bytes_per_sector
        self.fat_spc = fat_sectors_per_cluster
        self.fat_root = fat_root_entries
        self.fat_index = fat_index
        self.mbr_first_lba = mbr_first_lba
        self.scheme = mbr_scheme
        self.ebr_logical_count = ebr_logical_count
        self.logical_gap = logical_gap_sectors
        self.extended_slack = extended_slack_sectors
        self.extra_primary_type = extra_primary_type
        self.extra_primary_sectors = extra_primary_sectors
        self.extra_primary_first_lba = extra_primary_first_lba
        self.bootable_index = bootable_index
        self.volume_label = volume_label
        self.seed = seed
        self.image = bytearray(size_sectors * self.bps)
        self.fat_builder = ImageBuilder(
            fat_total_sectors, fat_bytes_per_sector, fat_sectors_per_cluster,
            root_entries=fat_root_entries, volume_label=volume_label,
        )
        self.fat_start_lba: int | None = None
        self.extended_start_lba: int | None = None
        self.logical_starts: list[int] = []
        self.extra_primary_lba: int | None = None

    # -- geometry ------------------------------------------------------
    @property
    def fat_sectors(self) -> int:
        return self.fat_total

    def _fat16_sectors(self) -> int:
        return self.fat_total

    def add_fat_content(self, mutate) -> None:
        mutate(self.fat_builder)

    def _place_primary(self, lba: int) -> None:
        self.fat_start_lba = lba
        self.extended_start_lba = None

    def _compute_layout(self) -> None:
        fat_secs = self._fat16_sectors()
        if self.scheme == "primary":
            if self.extra_primary_type is not None:
                fat_lba = self.mbr_first_lba
                extra_lba = (
                    self.extra_primary_first_lba
                    if self.extra_primary_first_lba is not None
                    else fat_lba + fat_secs + 2048
                )
                self.extra_primary_lba = extra_lba
                self._place_primary(fat_lba)
                self._extra_primary_slot = (
                    0 if extra_lba < fat_lba else 1
                )
            else:
                self._place_primary(self.mbr_first_lba)
            return
        # extended layout: EBR at ext start, logicals spaced by gap
        self.extended_start_lba = self.mbr_first_lba
        cur = self.mbr_first_lba + self.logical_gap
        starts = []
        for _ in range(self.ebr_logical_count):
            starts.append(cur)
            cur += fat_secs + self.logical_gap
        if not starts:
            raise AllocationError("extended card needs at least one logical")
        self.logical_starts = starts
        self.fat_index = min(self.fat_index, len(starts) - 1)
        ext_end = cur + self.extended_slack
        if ext_end > self.card_sectors:
            raise AllocationError(
                f"extended partition needs {ext_end} sectors but card has "
                f"{self.card_sectors}",
            )
        self._ext_end = ext_end
        self.fat_start_lba = starts[self.fat_index]

    # -- image assembly ------------------------------------------------
    def build(self) -> bytes:
        self._compute_layout()
        if self.scheme == "primary":
            if self.extra_primary_lba is not None:
                extra_slot = self._extra_primary_slot
                fat_slot = 1 - extra_slot
                self._write_primary_entry(
                    extra_slot, self.extra_primary_type,
                    self.extra_primary_lba, self.extra_primary_sectors,
                )
                self._write_primary_entry(
                    fat_slot, 0x06, self.fat_start_lba, self.fat_total,
                )
            else:
                self._write_primary_entry(
                    0, 0x06, self.fat_start_lba, self.fat_total,
                )
        else:
            self._write_primary_entry(
                0, 0x0F, self.extended_start_lba,
                self._ext_end - self.extended_start_lba,
            )
            if self.extra_primary_type is not None:
                pass
            self._write_ebr_chain()
        self._install_fat16(self.fat_start_lba)
        return bytes(self.image)

    def _write_primary_entry(self, slot: int, ptype: int, start: int,
                             sectors: int) -> None:
        off = G.MBR_PART_TABLE_OFF + slot * G.MBR_PART_ENTRY_SIZE
        boot = (G.PART_STATUS_BOOTABLE
                if self.bootable_index == slot else G.PART_STATUS_INACTIVE)
        self.image[off] = boot
        self.image[off + 4] = ptype
        struct.pack_into("<I", self.image, off + 8, start)
        struct.pack_into("<I", self.image, off + 12, sectors)

    def _write_ebr_chain(self) -> None:
        assert self.extended_start_lba is not None
        ext_start = self.extended_start_lba
        fat_secs = self._fat16_sectors()
        for i, start in enumerate(self.logical_starts):
            ebr_lba = start - self.logical_gap
            if ebr_lba < ext_start:
                raise AllocationError("EBR would precede the extended start")
            ptype = 0x06 if i == self.fat_index else 0x83
            self._write_ebr_entry(ebr_lba, 0, ptype, start - ebr_lba, fat_secs)
            if i + 1 < len(self.logical_starts):
                nxt_ebr = self.logical_starts[i + 1] - self.logical_gap
                self._write_ebr_entry(
                    ebr_lba, 1, 0x0F, nxt_ebr - ext_start,
                    self.card_sectors - nxt_ebr,
                )

    def _write_ebr_entry(self, lba: int, slot: int, ptype: int,
                         relative: int, sectors: int) -> None:
        base = lba * self.bps
        off = base + G.MBR_PART_TABLE_OFF + slot * G.MBR_PART_ENTRY_SIZE
        self.image[off + 4] = ptype
        struct.pack_into("<I", self.image, off + 8, relative)
        struct.pack_into("<I", self.image, off + 12, sectors)

    def _install_fat16(self, start_lba: int) -> None:
        fat_bytes = self.fat_builder.build()
        start = start_lba * self.bps
        self.image[start:start + len(fat_bytes)] = fat_bytes
        # boot signatures on MBR/EBRs are already there; ensure every used
        # partition-table sector carries 0xAA55
        sectors = {0}
        if self.scheme != "primary":
            sectors.add(self.extended_start_lba)
            for i, s in enumerate(self.logical_starts):
                sectors.add(s - self.logical_gap)
        for lba in sectors:
            struct.pack_into(
                "<H", self.image, lba * self.bps + G.MBR_SIGNATURE_OFF, 0xAA55,
            )
