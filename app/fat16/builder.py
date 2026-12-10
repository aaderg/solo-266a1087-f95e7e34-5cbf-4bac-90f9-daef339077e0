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
        self._now = self._dos_datetime()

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
