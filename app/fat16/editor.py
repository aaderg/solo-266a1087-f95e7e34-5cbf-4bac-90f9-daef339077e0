"""FAT16 mutating editor: streaming writes, cluster relocation and compaction.

All mutations write to a *temporary* image via fixed-size chunk copies and an
atomic ``os.replace`` at commit time, so a crash can only expose the complete
before or after image. Cluster payloads are streamed in bounded chunks: the
editor never holds an image-sized buffer, hence extra memory stays flat as the
image grows.
"""

from __future__ import annotations

import os
import shutil
import struct
import tempfile
from typing import BinaryIO, Callable, Iterator, Optional

from . import geometry as G
from .errors import (
    AllocationError,
    ConflictError,
    DirectoryError,
    NameError,
    NotFoundError,
)
from .geometry import (
    ATTR_ARCHIVE,
    ATTR_DIRECTORY,
    DIR_ATTR,
    DIR_FILE_SIZE,
    DIR_FST_CLUS_LO,
    DIR_NAME,
    DIR_WRT_DATE,
    DIR_WRT_TIME,
    DIR_ENTRY_SIZE,
    DELETED_FLAG,
    FAT_BAD,
    FAT_EOC,
    FAT_EOC_MIN,
    FAT_FREE,
    FIRST_DATA_CLUSTER,
    LAST_ENTRY_ORD,
)
from .io_util import Window
from .parser import Entry, ParsedImage, parse_image

COPY_CHUNK = 64 * 1024


class FatEditor:
    """Mutable view of a validated FAT16 image stored at ``path``.

    ``base`` is the byte offset of the FAT16 volume inside ``path``: zero for a
    bare disk, the partition offset for a whole-card image. Every parser offset
    is volume relative, so all patching happens through a :class:`Window` and
    can never touch the MBR, other partitions or untouched gaps.

    ``validator`` re-parses the committed file. It defaults to bare FAT16
    validation; card-backed editors pass the whole-card validator instead so a
    commit only publishes a fully valid card.
    """

    def __init__(self, path: str, parsed: ParsedImage, base: int = 0,
                 validator=None):
        self.path = path
        self.parsed = parsed
        self.geo: G.Geometry = parsed.geo
        self.fat: list[int] = parsed.fat
        self.base = base
        self.validator = validator or self._default_validator
        self.tmp_path: Optional[str] = None
        self.raw: Optional[BinaryIO] = None
        self.f: Optional[BinaryIO] = None

    @staticmethod
    def _default_validator(path: str) -> ParsedImage:
        with open(path, "rb") as check:
            size = os.fstat(check.fileno()).st_size
            return parse_image(check, size)

    def volume_offset(self) -> int:
        return self.base

    def volume_size(self) -> int:
        return self.geo.image_size

    # ------------------------------------------------------------------
    # Transaction lifecycle
    # ------------------------------------------------------------------
    def begin(self) -> None:
        """Copy the current image to a sibling temp file (streaming)."""
        directory = os.path.dirname(os.path.abspath(self.path))
        fd, self.tmp_path = tempfile.mkstemp(
            prefix=".fat16-tx-", dir=directory,
        )
        os.close(fd)
        with open(self.path, "rb") as src, open(self.tmp_path, "r+b") as dst:
            shutil.copyfileobj(src, dst, COPY_CHUNK)
        self.raw = open(self.tmp_path, "r+b")
        self.f = Window(self.raw, self.base) if self.base else self.raw

    def commit(self) -> None:
        assert self.f is not None and self.tmp_path is not None
        self.flush_fats()
        self.f.flush()
        os.fsync(self.f.fileno())
        self._close_files()
        os.replace(self.tmp_path, self.path)
        self.tmp_path = None
        # Re-parse from the committed image so all derived state is coherent.
        self.parsed = self.validator(self.path)
        self.fat = self.parsed.fat
        self.geo = self.parsed.geo
        self.base = getattr(self.parsed, "base_offset", self.base)

    def _close_files(self) -> None:
        if self.f is not None and self.f is not self.raw:
            self.f.close()
        elif self.raw is not None:
            self.raw.close()
        self.f = None
        self.raw = None

    def rollback(self) -> None:
        self._close_files()
        if self.tmp_path is not None:
            try:
                os.unlink(self.tmp_path)
            except FileNotFoundError:
                pass
            self.tmp_path = None

    def __enter__(self) -> "FatEditor":
        self.begin()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            self.commit()
        else:
            self.rollback()

    # ------------------------------------------------------------------
    # Low level patching
    # ------------------------------------------------------------------
    def _write_word(self, offset: int, value: int) -> None:
        self.f.seek(offset)
        self.f.write(struct.pack("<H", value & 0xFFFF))

    def _write_dword(self, offset: int, value: int) -> None:
        self.f.seek(offset)
        self.f.write(struct.pack("<I", value & 0xFFFFFFFF))

    def patch_fat(self, cluster: int, value: int) -> None:
        """Write one FAT entry into both FAT copies on disk."""
        self.fat[cluster] = value & 0xFFFF
        for idx in range(self.geo.num_fats):
            self._write_word(self.geo.fat_entry_offset(cluster, idx), value)

    def flush_fats(self) -> None:
        """Rewrite both complete FAT regions from the in-memory FAT."""
        raw = bytearray(self.geo.fat_byte_size)
        for i in range(len(self.fat)):
            struct.pack_into("<H", raw, i * 2, self.fat[i])
        # entries beyond the data region stay zero (raw is pre-zeroed)
        for idx in range(self.geo.num_fats):
            off = self.geo.fat_start_byte + idx * self.geo.fat_byte_size
            self.f.seek(off)
            self.f.write(raw)

    def patch_first_cluster(self, entry_offset: int, cluster: int) -> None:
        self._write_word(entry_offset + DIR_FST_CLUS_LO, cluster)

    def patch_file_size(self, entry_offset: int, size: int) -> None:
        self._write_dword(entry_offset + DIR_FILE_SIZE, size)

    def patch_directory_entry(self, entry_offset: int, name11: bytes,
                              attr: int, first_cluster: int,
                              file_size: int, dos_time: int,
                              dos_date: int) -> None:
        raw = bytearray(DIR_ENTRY_SIZE)
        raw[DIR_NAME:DIR_NAME + 11] = name11
        raw[DIR_ATTR] = attr
        struct.pack_into("<H", raw, DIR_WRT_TIME, dos_time)
        struct.pack_into("<H", raw, DIR_WRT_DATE, dos_date)
        struct.pack_into("<H", raw, DIR_FST_CLUS_LO, first_cluster)
        struct.pack_into("<I", raw, DIR_FILE_SIZE, file_size)
        self.f.seek(entry_offset)
        self.f.write(raw)

    def copy_cluster(self, src: int, dst: int) -> None:
        """Copy one cluster's payload with bounded memory."""
        length = self.geo.bytes_per_cluster
        src_off = self.geo.cluster_offset(src)
        dst_off = self.geo.cluster_offset(dst)
        remaining = length
        while remaining:
            chunk_size = min(COPY_CHUNK, remaining)
            self.f.seek(src_off + (length - remaining))
            buf = self.f.read(chunk_size)
            if len(buf) != chunk_size:
                raise DirectoryError(
                    f"short read while copying cluster {src}", cluster=src,
                )
            self.f.seek(dst_off + (length - remaining))
            self.f.write(buf)
            remaining -= chunk_size

    # ------------------------------------------------------------------
    # Directory slot helpers
    # ------------------------------------------------------------------
    def _dir_slot_offsets(self, dir_head: int) -> list[tuple[int, bytes]]:
        slots: list[tuple[int, bytes]] = []
        if dir_head == 0:
            start = self.geo.root_dir_start_byte
            count = self.geo.root_dir_byte_size // DIR_ENTRY_SIZE
            for i in range(count):
                off = start + i * DIR_ENTRY_SIZE
                self.f.seek(off)
                slots.append((off, self.f.read(DIR_ENTRY_SIZE)))
            return slots
        chain = self.parsed.chain_of(dir_head)
        for cluster in chain:
            start = self.geo.cluster_offset(cluster)
            for i in range(self.geo.bytes_per_cluster // DIR_ENTRY_SIZE):
                off = start + i * DIR_ENTRY_SIZE
                self.f.seek(off)
                slots.append((off, self.f.read(DIR_ENTRY_SIZE)))
        return slots

    def find_free_slot(self, dir_head: int) -> tuple[int, bool]:
        """Return (absolute offset, is_new_terminator_slot).

        Reuses a deleted (0xE5) slot when available, otherwise the slot right
        after the last used entry. Raises when the directory is full.
        """
        slots = self._dir_slot_offsets(dir_head)
        last_used = -1
        for idx, (off, raw) in enumerate(slots):
            first = raw[DIR_NAME]
            if first == DELETED_FLAG:
                return off, False
            if first != LAST_ENTRY_ORD:
                last_used = idx
        target = last_used + 1
        if target >= len(slots):
            raise AllocationError(
                f"directory at cluster {dir_head} has no free 32 byte slot",
            )
        return slots[target][0], True

    def find_entry_offset(self, name11: bytes, dir_head: int) -> int:
        for off, raw in self._dir_slot_offsets(dir_head):
            if raw[DIR_NAME] == LAST_ENTRY_ORD:
                break
            if raw[DIR_NAME] == DELETED_FLAG:
                continue
            if raw[DIR_NAME:DIR_NAME + 11] == name11:
                return off
        raise NotFoundError(f"entry {name11!r} not found in directory {dir_head}")

    # ------------------------------------------------------------------
    # Cluster chain manipulation
    # ------------------------------------------------------------------
    def _chain_head_owner_entry(self, head_cluster: int) -> Optional[Entry]:
        """Directory entry owning the chain keyed by ``head_cluster``.

        Falls back to the cached ownership map so a head still resolves while
        entry first-cluster numbers are being rewritten during a permutation.
        """
        existing = self.parsed.entries_by_head.get(head_cluster)
        if existing is not None:
            return existing
        # find any cluster still tagged with this owner head, then locate the
        # entry that points at that cluster
        sample = next(
            (c for c, owner in self.parsed.owners.items() if owner == head_cluster),
            None,
        )
        if sample is not None:
            for e in self.parsed.all_entries:
                if e.first_cluster == sample:
                    return e
        for e in self.parsed.all_entries:
            if e.first_cluster == head_cluster:
                return e
        return None

    def _all_chain_heads(self) -> set[int]:
        """Current chain heads = allocated clusters with no FAT predecessor."""
        allocated = [
            c for c in range(FIRST_DATA_CLUSTER, self.geo.max_cluster + 1)
            if self.fat[c] != FAT_FREE and self.fat[c] != FAT_BAD
        ]
        has_predecessor: set[int] = set()
        for c in allocated:
            value = self.fat[c]
            if FIRST_DATA_CLUSTER <= value <= self.geo.max_cluster:
                has_predecessor.add(value)
        return {c for c in allocated if c not in has_predecessor}

    def _predecessor_of(self, cluster: int) -> Optional[int]:
        """Cluster whose FAT entry points at ``cluster`` (None if chain head)."""
        for c in range(FIRST_DATA_CLUSTER, self.geo.max_cluster + 1):
            value = self.fat[c]
            if FAT_EOC_MIN <= value:
                continue
            if value == cluster:
                return c
        return None

    def move_cluster(self, src: int, dst: int) -> None:
        """Relocate one allocated cluster to free cluster ``dst``.

        Keeps every FAT pointer, directory first-cluster field and, for moved
        directory heads, the child ``.`` and ``..`` back-pointers coherent.
        """
        if self.fat[dst] != FAT_FREE:
            raise AllocationError(
                f"move target {dst} is not free", cluster=dst,
            )
        # A chain head has no FAT predecessor. This is derived from the live
        # FAT rather than the cached ownership map, which may carry stale head
        # numbers while a multi-move permutation is in progress.
        pred = self._predecessor_of(src)
        old_value = self.fat[src]
        is_head_move = pred is None
        old_owner_head = self.parsed.owners.get(src)
        if old_owner_head is None:
            raise AllocationError(
                f"cannot move unowned cluster {src}", cluster=src,
            )
        new_owner_head = dst if is_head_move else old_owner_head
        entry = (
            self._chain_head_owner_entry(old_owner_head)
            if is_head_move else None
        )

        # 1) data payload
        self.copy_cluster(src, dst)
        # 2) FAT topology
        self.patch_fat(dst, old_value)
        if is_head_move:
            # src is a chain head: patch the owning directory entry
            if entry is None:
                raise DirectoryError(
                    f"chain head cluster {src} has no owning directory entry",
                    cluster=src,
                )
            self.patch_first_cluster(entry.entry_offset, dst)
            entry.first_cluster = dst
            if entry.is_dir:
                # every slot inside this directory (its own "."/".." and all
                # child entries) travels with the cluster payload, so all the
                # cached absolute byte offsets shift by the same delta
                delta = self.geo.cluster_offset(dst) - self.geo.cluster_offset(src)
                entry.dot_offset += delta
                entry.dotdot_offset += delta
                # "." inside the moved directory points at the new head
                self.patch_first_cluster(entry.dot_offset, dst)
                for child in entry.children:
                    child.entry_offset += delta
                    if child.is_dir:
                        # child subdirectory's ".." points at this new head
                        if child.dotdot_offset is not None:
                            self.patch_first_cluster(child.dotdot_offset, dst)
        else:
            self.patch_fat(pred, dst)
        # 3) release the old cluster last
        self.patch_fat(src, FAT_FREE)

        # 4) keep parsed ownership / chain metadata coherent in memory
        self.parsed.owners.pop(src, None)
        for c, owner in list(self.parsed.owners.items()):
            if owner == old_owner_head:
                self.parsed.owners[c] = new_owner_head
        self.parsed.owners[dst] = new_owner_head
        cached = self.parsed.chains.pop(old_owner_head, None)
        if cached is None:
            # the cached chain may still be keyed by a pre-move head number
            for old_key, chain in list(self.parsed.chains.items()):
                if src in chain:
                    cached = self.parsed.chains.pop(old_key)
                    break
        if cached is not None:
            self.parsed.chains[new_owner_head] = [
                dst if c == src else c for c in cached
            ]
        # re-key the entry index; drop any stale key that no longer is a head
        self.parsed.entries_by_head.pop(old_owner_head, None)
        if is_head_move and entry is not None:
            self.parsed.entries_by_head[dst] = entry
        else:
            owner_entry = self._chain_head_owner_entry(new_owner_head)
            if owner_entry is not None:
                self.parsed.entries_by_head[new_owner_head] = owner_entry

    def free_chain(self, head: int) -> int:
        """Release a whole chain; returns number of clusters freed."""
        count = 0
        cur = head
        seen: set[int] = set()
        while (FIRST_DATA_CLUSTER <= cur <= self.geo.max_cluster
               and cur not in seen):
            seen.add(cur)
            nxt = self.fat[cur]
            self.patch_fat(cur, FAT_FREE)
            self.parsed.owners.pop(cur, None)
            count += 1
            if nxt >= FAT_EOC_MIN:
                break
            cur = nxt
        self.parsed.chains.pop(head, None)
        self.parsed.entries_by_head.pop(head, None)
        return count

    def _entry_at_offset(self, offset: int) -> Optional[Entry]:
        return next(
            (e for e in self.parsed.all_entries if e.entry_offset == offset),
            None,
        )

    def _detach_entry(self, entry: Entry) -> None:
        """Remove an entry from all in-memory tree/owner structures.

        Used before an overwrite frees its old clusters so compaction never
        mistakes the stale first-cluster field for a still-allocated head.
        """
        self.parsed.all_entries = [
            e for e in self.parsed.all_entries if e is not entry
        ]
        self.parsed.root_entries = [
            e for e in self.parsed.root_entries if e is not entry
        ]
        for e in self.parsed.all_entries:
            e.children = [c for c in e.children if c is not entry]
        self.parsed.entries_by_head.pop(entry.first_cluster, None)
        self.parsed.chains.pop(entry.first_cluster, None)
        for c, owner in list(self.parsed.owners.items()):
            if owner == entry.first_cluster:
                self.parsed.owners.pop(c, None)

    # ------------------------------------------------------------------
    # Contiguous allocation and online compaction
    # ------------------------------------------------------------------
    def find_contiguous_run(self, count: int) -> Optional[int]:
        run = 0
        start = FIRST_DATA_CLUSTER
        for c in range(FIRST_DATA_CLUSTER, self.geo.max_cluster + 1):
            if self.fat[c] == FAT_FREE:
                if run == 0:
                    start = c
                run += 1
                if run == count:
                    return start
            else:
                run = 0
        return None

    def compact(self) -> None:
        """Relocate all allocated clusters to a dense prefix of the data region.

        Uses the classic single-spare permutation algorithm: at most one free
        cluster is needed as scratch space and every cluster is copied a
        constant small number of times regardless of fragmentation.
        """
        targets = [
            c for c in range(FIRST_DATA_CLUSTER, self.geo.max_cluster + 1)
            if self.fat[c] != FAT_FREE and self.fat[c] != FAT_BAD
        ]
        if not targets:
            return
        free = [
            c for c in range(FIRST_DATA_CLUSTER, self.geo.max_cluster + 1)
            if self.fat[c] == FAT_FREE
        ]
        if not free:
            raise AllocationError(
                "compaction requires at least one free cluster as scratch space",
            )
        spare = free[0]
        # destination slot i is the i-th data cluster id; relocate owners via
        # the single spare cluster, never overwriting unreplicated payload.
        for i, dst in enumerate(
            range(FIRST_DATA_CLUSTER, FIRST_DATA_CLUSTER + len(targets))
        ):
            src = targets[i]
            if src == dst:
                continue
            if self.fat[dst] == FAT_FREE:
                self.move_cluster(src, dst)
                targets[i] = dst
                if src == spare:
                    spare = src
                continue
            # dst is occupied by another owner: evict it into the spare first
            self.move_cluster(dst, spare)
            for j in range(i, len(targets)):
                if targets[j] == dst:
                    targets[j] = spare
                    break
            old_spare = spare
            self.move_cluster(src, dst)
            targets[i] = dst
            spare = src if src == old_spare else old_spare

    def allocate(self, count: int, contiguous: bool) -> list[int]:
        """Reserve ``count`` clusters, compacting online when required.

        Total free space is always sufficient at the call sites; compaction is
        only triggered when a contiguous run is requested but unavailable.
        """
        if count == 0:
            return []
        free_count = sum(
            1 for c in range(FIRST_DATA_CLUSTER, self.geo.max_cluster + 1)
            if self.fat[c] == FAT_FREE
        )
        if free_count < count:
            raise AllocationError(
                f"not enough free clusters: need {count}, have {free_count}",
            )
        if contiguous:
            head = self.find_contiguous_run(count)
            if head is None:
                self.compact()
                head = self.find_contiguous_run(count)
                if head is None:
                    raise AllocationError(
                        f"after compaction still no contiguous run of {count}",
                    )
            chain = list(range(head, head + count))
        else:
            chain = [
                c for c in range(FIRST_DATA_CLUSTER, self.geo.max_cluster + 1)
                if self.fat[c] == FAT_FREE
            ][:count]
        for i, c in enumerate(chain):
            self.patch_fat(c, chain[i + 1] if i + 1 < len(chain) else FAT_EOC)
            self.parsed.owners[c] = chain[0]
        self.parsed.chains[chain[0]] = chain
        return chain

    # ------------------------------------------------------------------
    # File / directory operations
    # ------------------------------------------------------------------
    @staticmethod
    def _dos_now() -> tuple[int, int]:
        import time
        t = time.gmtime()
        dos_time = ((t.tm_hour & 31) << 11) | ((t.tm_min & 63) << 5) | (
            (t.tm_sec // 2) & 31
        )
        dos_date = (((t.tm_year - 1980) & 127) << 9) | (
            (t.tm_mon & 15) << 5
        ) | (t.tm_mday & 31)
        return dos_time, dos_date

    def resolve_dir_head(self, components: list[str]) -> int:
        """Resolve a path of existing directory components to a chain head."""
        head = 0
        entries = self.parsed.root_entries
        for comp in components:
            match = next(
                (e for e in entries
                 if not e.is_volume_label and e.name == comp.upper()),
                None,
            )
            if match is None:
                raise NotFoundError(f"directory {comp!r} not found")
            if not match.is_dir:
                raise DirectoryError(f"{comp!r} is not a directory")
            head = match.first_cluster
            entries = match.children
        return head

    def delete_entry(self, components: list[str]) -> None:
        parent_components = components[:-1]
        name11 = G.encode_name(components[-1])
        dir_head = self.resolve_dir_head(parent_components)
        offset = self.find_entry_offset(name11, dir_head)
        self.f.seek(offset)
        raw = self.f.read(DIR_ENTRY_SIZE)
        attr = raw[DIR_ATTR]
        head = struct.unpack_from("<H", raw, DIR_FST_CLUS_LO)[0]
        if attr & ATTR_DIRECTORY:
            # refuse non-empty directories (they still contain entries)
            entry = next(
                (e for e in self.parsed.all_entries
                 if e.entry_offset == offset),
                None,
            )
            if entry is not None and any(
                not c.is_volume_label for c in entry.children
            ):
                raise DirectoryError(
                    f"directory {components[-1]!r} is not empty",
                )
        if head != 0:
            self.free_chain(head)
        self.f.seek(offset)
        self.f.write(bytes([DELETED_FLAG]) + raw[1:])

    def write_file(
        self,
        components: list[str],
        reader: Callable[[int], bytes],
        size: int,
        contiguous: bool,
    ) -> dict:
        """Create or overwrite a file, streaming its content from ``reader``.

        ``reader(n)`` returns up to ``n`` bytes (empty bytes at EOF). When an
        overwrite happens the old clusters are released first; the combined
        free space is therefore always enough, and online compaction creates a
        contiguous run when fragmentation would otherwise block it.
        """
        if size < 0:
            raise NameError("negative file size")
        name11 = G.encode_name(components[-1])
        dir_head = self.resolve_dir_head(components[:-1])

        # reject duplicate names other than the overwritten target
        for _off, raw in self._dir_slot_offsets(dir_head):
            if raw[DIR_NAME] in (LAST_ENTRY_ORD, DELETED_FLAG):
                continue
            if raw[DIR_NAME:DIR_NAME + 11] == name11:
                if raw[DIR_ATTR] & ATTR_DIRECTORY:
                    raise ConflictError(
                        f"{components[-1]!r} exists as a directory",
                    )
                break

        existing_offset: Optional[int] = None
        existing_head = 0
        existing_entry: Optional[Entry] = None
        try:
            existing_offset = self.find_entry_offset(name11, dir_head)
            self.f.seek(existing_offset)
            raw = self.f.read(DIR_ENTRY_SIZE)
            existing_head = struct.unpack_from("<H", raw, DIR_FST_CLUS_LO)[0]
        except NotFoundError:
            pass
        if existing_head:
            existing_entry = self._entry_at_offset(existing_offset)
            if existing_entry is not None:
                self._detach_entry(existing_entry)
            self.free_chain(existing_head)

        n_clusters = (
            (size + self.geo.bytes_per_cluster - 1) // self.geo.bytes_per_cluster
        )
        chain = self.allocate(n_clusters, contiguous=contiguous)
        head = chain[0] if chain else 0

        # stream payload into the chain, one bounded chunk at a time
        remaining = size
        for cluster in chain:
            cluster_left = self.geo.bytes_per_cluster
            off = self.geo.cluster_offset(cluster)
            # zero the full cluster first (also clears old slack bytes)
            self.f.seek(off)
            zero_left = self.geo.bytes_per_cluster
            while zero_left:
                step = min(COPY_CHUNK, zero_left)
                self.f.write(b"\x00" * step)
                zero_left -= step
            self.f.seek(off)
            while cluster_left and remaining:
                want = min(COPY_CHUNK, cluster_left, remaining)
                buf = reader(want)
                if not buf:
                    raise DirectoryError(
                        f"upload stream ended early: {remaining} byte(s) missing",
                    )
                self.f.write(buf)
                cluster_left -= len(buf)
                remaining -= len(buf)
        # drain anything left? callers guarantee exactly `size` bytes; verify
        if remaining != 0:
            raise DirectoryError(
                f"upload stream ended early: {remaining} byte(s) missing",
            )

        slot_offset, _is_new = (
            (existing_offset, False) if existing_offset is not None
            else self.find_free_slot(dir_head)
        )
        dos_time, dos_date = self._dos_now()
        self.patch_directory_entry(
            slot_offset, name11, ATTR_ARCHIVE, head, size, dos_time, dos_date,
        )
        return {
            "name": G.decode_name(name11),
            "first_cluster": head,
            "size": size,
            "clusters": n_clusters,
            "contiguous": contiguous,
        }

    def create_directory(self, components: list[str]) -> int:
        name11 = G.encode_name(components[-1])
        dir_head = self.resolve_dir_head(components[:-1])
        try:
            self.find_entry_offset(name11, dir_head)
            raise ConflictError(f"{components[-1]!r} already exists")
        except NotFoundError:
            pass
        chain = self.allocate(1, contiguous=False)
        head = chain[0]
        slot_offset, _ = self.find_free_slot(dir_head)
        dos_time, dos_date = self._dos_now()
        self.patch_directory_entry(
            slot_offset, name11, ATTR_DIRECTORY, head, 0, dos_time, dos_date,
        )
        # fresh cluster content: "." then ".." then terminator
        off = self.geo.cluster_offset(head)
        dot = bytearray(DIR_ENTRY_SIZE)
        dot[DIR_NAME:DIR_NAME + 11] = b".          "
        dot[DIR_ATTR] = ATTR_DIRECTORY
        struct.pack_into("<H", dot, DIR_FST_CLUS_LO, head)
        struct.pack_into("<H", dot, DIR_WRT_TIME, dos_time)
        struct.pack_into("<H", dot, DIR_WRT_DATE, dos_date)
        dotdot = bytearray(DIR_ENTRY_SIZE)
        dotdot[DIR_NAME:DIR_NAME + 11] = b"..         "
        dotdot[DIR_ATTR] = ATTR_DIRECTORY
        struct.pack_into("<H", dotdot, DIR_FST_CLUS_LO, dir_head)
        struct.pack_into("<H", dotdot, DIR_WRT_TIME, dos_time)
        struct.pack_into("<H", dotdot, DIR_WRT_DATE, dos_date)
        self.f.seek(off)
        self.f.write(bytes(dot) + bytes(dotdot) + b"\x00" * DIR_ENTRY_SIZE)
        return head

    # ------------------------------------------------------------------
    # Streaming reads
    # ------------------------------------------------------------------
    def read_file_chunks(self, entry: Entry) -> Iterator[bytes]:
        remaining = entry.file_size
        if entry.first_cluster == 0:
            return
        for cluster in self.parsed.chain_of(entry.first_cluster):
            if remaining == 0:
                break
            off = self.geo.cluster_offset(cluster)
            left = min(self.geo.bytes_per_cluster, remaining)
            streamed = 0
            while streamed < left:
                step = min(COPY_CHUNK, left - streamed)
                self.f.seek(off + streamed)
                buf = self.f.read(step)
                if not buf:
                    raise DirectoryError(
                        f"unexpected EOF reading cluster {cluster}",
                        cluster=cluster,
                    )
                yield buf
                streamed += len(buf)
            remaining -= left
