"""Streaming FAT16 parser with exhaustive structural validation.

The parser only keeps the FAT (at most ~128 KiB for FAT16) and directory
metadata in memory; file content and cluster data are always streamed from the
underlying file object, so peak extra memory does not grow with image length.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import BinaryIO, Iterator, Optional

from . import geometry as G
from .errors import (
    BadClusterError,
    ChainError,
    CrossLinkError,
    DirectoryCycleError,
    DirectoryError,
    FatMismatchError,
    LengthMismatchError,
    NameError,
    NotFoundError,
    OrphanClusterError,
)
from .geometry import (
    ATTR_DIRECTORY,
    ATTR_LONG_NAME,
    ATTR_VOLUME_ID,
    DIR_ATTR,
    DIR_FILE_SIZE,
    DIR_FST_CLUS_HI,
    DIR_FST_CLUS_LO,
    DIR_NAME,
    DIR_ENTRY_SIZE,
    FAT_BAD,
    FAT_EOC_MIN,
    FAT_FREE,
    FAT_RESERVED_MIN,
    FIRST_DATA_CLUSTER,
)

# Pseudo cluster id for the fixed-size root directory (it has no FAT chain).
ROOT_PSEUDO_CLUSTER = 0


@dataclass
class Entry:
    """One parsed 8.3 directory entry."""

    name: str                      # decoded display name (upper case)
    name_field: bytes              # raw 11 byte directory name field
    attr: int
    is_dir: bool
    is_volume_label: bool
    first_cluster: int             # 0 means empty / no data
    file_size: int
    entry_offset: int              # absolute offset of this 32 byte entry
    dir_chain_head: int            # head cluster of the containing directory
    dir_name: str                  # display path of containing directory
    first_cluster_hi: int
    # populated for directories after the full tree is built
    children: list["Entry"] = field(default_factory=list)
    # absolute byte offsets of the "." / ".." entries (for editors)
    dot_offset: Optional[int] = None
    dotdot_offset: Optional[int] = None

    @property
    def is_file(self) -> bool:
        return not self.is_dir and not self.is_volume_label

    def to_tree(self) -> dict:
        node = {
            "name": self.name,
            "type": "directory" if self.is_dir else "file",
            "first_cluster": self.first_cluster if self.first_cluster else None,
        }
        if self.is_file:
            node["size"] = self.file_size
        else:
            node["children"] = [
                c.to_tree() for c in self.children
                if not c.is_volume_label
            ]
        return node


@dataclass
class ParsedImage:
    """Result of a successful parse / validation pass."""

    geo: G.Geometry
    fat: list[int]                 # authoritative FAT, one int per entry
    root_entries: list[Entry]
    # every entry (files + dirs, excluding volume labels), keyed by head cluster
    entries_by_head: dict[int, Entry]
    all_entries: list[Entry]
    # cluster -> owner chain head cluster, for every reachable data cluster
    owners: dict[int, int]
    orphan_clusters: list[int]
    bad_clusters: list[int]
    volume_label: Optional[Entry]
    # chain head cluster -> ordered list of clusters, cached
    chains: dict[int, list[int]]
    # byte offset of this FAT16 volume inside its container file (0 for bare)
    base_offset: int = 0
    # whole-card layout when this volume came from an MBR image, else None
    card: object = None

    # -- FAT helpers ------------------------------------------------------
    def chain_of(self, head: int) -> list[int]:
        if head in self.chains:
            return self.chains[head]
        chain = list(walk_chain(self.fat, head, self.geo))
        self.chains[head] = chain
        return chain

    def free_clusters(self) -> list[int]:
        return [
            c for c in range(FIRST_DATA_CLUSTER, self.geo.max_cluster + 1)
            if self.fat[c] == FAT_FREE
        ]

    def stats(self) -> dict:
        total = self.geo.total_clusters
        free = len(self.free_clusters())
        bad = len(self.bad_clusters)
        return {
            "total_clusters": total,
            "free_clusters": free,
            "used_clusters": total - free - bad,
            "bad_clusters": bad,
            "largest_contiguous_free": largest_contiguous_free(self.fat, self.geo),
            "bytes_per_cluster": self.geo.bytes_per_cluster,
        }

    def tree(self) -> dict:
        return {
            "name": "/",
            "type": "directory",
            "children": [
                e.to_tree() for e in self.root_entries
                if not e.is_volume_label
            ],
        }

    def resolve(self, components: list[str]) -> Entry:
        if not components:
            raise DirectoryError("root directory has no single entry")
        current_entries = self.root_entries
        target: Optional[Entry] = None
        for depth, comp in enumerate(components):
            upper = comp.upper()
            target = None
            for e in current_entries:
                if e.is_volume_label:
                    continue
                if e.name == upper:
                    target = e
                    break
            if target is None:
                raise NotFoundError(
                    f"path component {comp!r} not found",
                )
            if depth < len(components) - 1:
                if not target.is_dir:
                    raise DirectoryError(
                        f"{target.name!r} is a file but a path continues through it",
                    )
                current_entries = target.children
        assert target is not None
        return target

    def parent_of(self, components: list[str]) -> tuple[Entry | None, list[Entry]]:
        """Return (parent entry or None for root, sibling entry list)."""
        if not components:
            raise DirectoryError("no parent for root")
        siblings = self.root_entries
        parent: Optional[Entry] = None
        for comp in components[:-1]:
            upper = comp.upper()
            nxt = None
            for e in siblings:
                if not e.is_volume_label and e.name == upper:
                    nxt = e
                    break
            if nxt is None:
                raise NotFoundError(f"directory {comp!r} not found")
            if not nxt.is_dir:
                raise DirectoryError(f"{nxt.name!r} is not a directory")
            parent = nxt
            siblings = nxt.children
        return parent, siblings


def walk_chain(fat: list[int], head: int, geo: G.Geometry) -> Iterator[int]:
    """Yield clusters of a chain. Structural FAT errors are raised."""
    if not geo.cluster_in_range(head):
        raise BadClusterError(
            f"chain head {head} is outside data clusters "
            f"2..{geo.max_cluster}",
            cluster=head,
        )
    seen: set[int] = set()
    current = head
    while True:
        if current in seen:
            raise ChainError(
                f"cluster chain loops at cluster {current}",
                cluster=current,
            )
        if not geo.cluster_in_range(current):
            raise BadClusterError(
                f"FAT points to cluster {current} outside the data region",
                cluster=current,
            )
        seen.add(current)
        yield current
        nxt = fat[current]
        if nxt == FAT_FREE:
            raise ChainError(
                f"cluster {current} is marked free in the middle of a chain",
                cluster=current,
            )
        if nxt == FAT_BAD:
            raise BadClusterError(
                f"cluster {current} chains into a bad-cluster marker",
                cluster=current,
            )
        if FAT_RESERVED_MIN <= nxt < FAT_EOC_MIN:
            raise ChainError(
                f"cluster {current} chains into reserved FAT value 0x{nxt:04X}",
                cluster=current,
            )
        if nxt >= FAT_EOC_MIN:
            return
        current = nxt


def largest_contiguous_free(fat: list[int], geo: G.Geometry) -> int:
    best = run = 0
    for c in range(FIRST_DATA_CLUSTER, geo.max_cluster + 1):
        if fat[c] == FAT_FREE:
            run += 1
            best = max(best, run)
        else:
            run = 0
    return best


def read_fat(f: BinaryIO, geo: G.Geometry) -> list[int]:
    """Read FAT #0, verify FAT #1 is byte identical, return FAT entries."""
    f.seek(geo.fat_start_byte)
    fat0_raw = f.read(geo.fat_byte_size)
    if len(fat0_raw) != geo.fat_byte_size:
        raise FatMismatchError(
            "FAT #0 extends past end of image",
            offset=geo.fat_start_byte + len(fat0_raw),
        )
    f.seek(geo.fat_start_byte + geo.fat_byte_size)
    fat1_raw = f.read(geo.fat_byte_size)
    if len(fat1_raw) != geo.fat_byte_size:
        raise FatMismatchError(
            "FAT #1 extends past end of image",
            offset=geo.fat_start_byte + geo.fat_byte_size + len(fat1_raw),
        )
    if fat0_raw != fat1_raw:
        for i in range(geo.fat_byte_size):
            if fat0_raw[i] != fat1_raw[i]:
                off = geo.fat_start_byte + geo.fat_byte_size + i
                cluster = i // 2
                raise FatMismatchError(
                    f"dual FATs differ at entry {cluster} "
                    f"(FAT0=0x{fat0_raw[i]:02X} FAT1=0x{fat1_raw[i]:02X})",
                    offset=off,
                    cluster=cluster,
                )
    # Only entries 0..max_cluster describe data clusters; the rest of the FAT
    # region is padding and must be zero. Keeping just the meaningful entries
    # bounds parser memory to the cluster count rather than the FAT sectors.
    count = geo.max_cluster + 1
    for i in range(count, geo.fat_entries):
        value = struct.unpack_from("<H", fat0_raw, i * 2)[0]
        if value != 0:
            raise ChainError(
                f"FAT entry {i} beyond the last data cluster is non-zero "
                f"(0x{value:04X})",
                cluster=i,
            )
    fat = [0] * count
    for i in range(count):
        fat[i] = struct.unpack_from("<H", fat0_raw, i * 2)[0]
    return fat


def _check_fat_header(fat: list[int], geo: G.Geometry) -> None:
    if len(fat) < 3:
        raise ChainError("FAT is too small to contain the two reserved entries")
    expected0 = (0xFF00 | geo.media) & 0xFFFF
    if fat[0] != expected0:
        raise ChainError(
            f"FAT[0] = 0x{fat[0]:04X}, expected media descriptor 0x{expected0:04X}",
            cluster=0,
        )
    if not (FAT_EOC_MIN <= fat[1] <= 0xFFFF):
        raise ChainError(
            f"FAT[1] = 0x{fat[1]:04X} is not a valid EOC marker",
            cluster=1,
        )


def _parse_entry(
    raw: bytes,
    offset: int,
    dir_chain_head: int,
    dir_name: str,
) -> Optional[Entry]:
    """Parse one 32-byte slot. Returns None for free slots / terminator."""
    first_byte = raw[DIR_NAME]
    if first_byte in (0x00, G.FREE_ENTRY_ORD):
        return None
    attr = raw[DIR_ATTR]
    if attr == ATTR_LONG_NAME:
        raise DirectoryError(
            "long-file-name (LFN) entries are not supported; only pure 8.3 "
            "directory entries are accepted",
            offset=offset,
        )
    name_field = raw[DIR_NAME:DIR_NAME + 11]
    # 0x05 is the documented escape for a name beginning with 0xE5.
    if name_field[0] == 0x05:
        name_field = bytes([0xE5]) + name_field[1:]
    if b"\x00" in name_field:
        raise DirectoryError(
            "NUL byte inside the 8.3 name field", offset=offset,
        )
    name = G.decode_name(name_field)
    hi = struct.unpack_from("<H", raw, DIR_FST_CLUS_HI)[0]
    if hi != 0:
        raise DirectoryError(
            f"FAT16 entry {name!r} has non-zero high first-cluster word {hi}",
            offset=offset + DIR_FST_CLUS_HI,
        )
    first_cluster = struct.unpack_from("<H", raw, DIR_FST_CLUS_LO)[0]
    file_size = struct.unpack_from("<I", raw, DIR_FILE_SIZE)[0]
    is_dir = bool(attr & ATTR_DIRECTORY)
    is_label = bool(attr & ATTR_VOLUME_ID) and not is_dir
    if is_label:
        # Volume labels live in the root and carry no data.
        if first_cluster != 0 or file_size != 0:
            raise DirectoryError(
                "volume label entry must have zero first cluster and size",
                offset=offset,
            )
    return Entry(
        name=name,
        name_field=raw[DIR_NAME:DIR_NAME + 11],
        attr=attr,
        is_dir=is_dir,
        is_volume_label=is_label,
        first_cluster=first_cluster,
        file_size=file_size,
        entry_offset=offset,
        dir_chain_head=dir_chain_head,
        dir_name=dir_name,
        first_cluster_hi=hi,
    )


def _iter_dir_slots(
    f: BinaryIO,
    geo: G.Geometry,
    fat: list[int],
    chain_head: int,
) -> Iterator[tuple[bytes, int]]:
    """Yield (32 raw bytes, absolute offset) for every slot of a directory."""
    if chain_head == ROOT_PSEUDO_CLUSTER:
        f.seek(geo.root_dir_start_byte)
        remaining = geo.root_dir_byte_size
        while remaining >= DIR_ENTRY_SIZE:
            raw = f.read(DIR_ENTRY_SIZE)
            off = geo.root_dir_start_byte + (geo.root_dir_byte_size - remaining)
            yield raw, off
            remaining -= DIR_ENTRY_SIZE
        return
    for cluster in walk_chain(fat, chain_head, geo):
        start = geo.cluster_offset(cluster)
        for slot in range(geo.bytes_per_cluster // DIR_ENTRY_SIZE):
            f.seek(start + slot * DIR_ENTRY_SIZE)
            raw = f.read(DIR_ENTRY_SIZE)
            if len(raw) != DIR_ENTRY_SIZE:
                raise ChainError(
                    f"directory cluster {cluster} is truncated on disk",
                    offset=start + slot * DIR_ENTRY_SIZE,
                    cluster=cluster,
                )
            yield raw, start + slot * DIR_ENTRY_SIZE


def _check_dot_entries(
    entries: list[Entry],
    head: int,
    parent_head: int,
    is_root: bool,
) -> None:
    if is_root:
        return
    dots = {e.name_field: e for e in entries if e.name in (".", "..")}
    dot = next((e for e in entries if e.name == "."), None)
    dotdot = next((e for e in entries if e.name == ".."), None)
    if dot is None or dotdot is None:
        raise DirectoryError(
            f"directory at cluster {head} is missing a '.' or '..' entry",
            cluster=head,
        )
    if not dot.is_dir or not dotdot.is_dir:
        raise DirectoryError(
            f"directory at cluster {head}: '.'/'..' must carry the directory "
            "attribute",
            cluster=head,
        )
    if dot.file_size != 0 or dotdot.file_size != 0:
        raise DirectoryError(
            f"directory at cluster {head}: '.'/'..' must have zero size",
            cluster=head,
        )
    if dot.first_cluster != head:
        raise DirectoryError(
            f"directory at cluster {head}: '.' points to cluster "
            f"{dot.first_cluster} instead of {head}",
            offset=dot.entry_offset + DIR_FST_CLUS_LO,
            cluster=head,
        )
    expected_parent = parent_head if parent_head != ROOT_PSEUDO_CLUSTER else 0
    if dotdot.first_cluster != expected_parent:
        raise DirectoryError(
            f"directory at cluster {head}: '..' points to cluster "
            f"{dotdot.first_cluster} instead of {expected_parent}",
            offset=dotdot.entry_offset + DIR_FST_CLUS_LO,
            cluster=head,
        )


def parse_image(f: BinaryIO, image_size: int) -> ParsedImage:
    """Fully validate an image and return its parsed representation.

    Raises a :class:`FatError` subclass for every structural problem.
    """
    f.seek(0)
    boot = f.read(G.BOOT_SECTOR_SIZE)
    geo = G.Geometry(boot)
    geo.validate_fits(image_size)
    if geo.total_clusters < G.FAT16_MIN_CLUSTERS:
        raise ChainError(
            f"only {geo.total_clusters} data clusters: FAT16 requires at least "
            f"{G.FAT16_MIN_CLUSTERS} (smaller volumes are FAT12)",
            cluster=FIRST_DATA_CLUSTER,
        )
    if geo.total_clusters > G.FAT16_MAX_CLUSTERS:
        raise ChainError(
            f"{geo.total_clusters} data clusters exceed the FAT16 limit of "
            f"{G.FAT16_MAX_CLUSTERS}",
            cluster=FIRST_DATA_CLUSTER,
        )

    fat = read_fat(f, geo)
    _check_fat_header(fat, geo)

    parsed = ParsedImage(
        geo=geo,
        fat=fat,
        root_entries=[],
        entries_by_head={},
        all_entries=[],
        owners={},
        orphan_clusters=[],
        bad_clusters=[],
        volume_label=None,
        chains={},
    )

    seen_dir_heads: set[int] = set()
    # BFS over directories, detecting directory cycles through chain heads.
    pending: list[tuple[int, int, list[Entry], str]] = [
        (ROOT_PSEUDO_CLUSTER, ROOT_PSEUDO_CLUSTER, parsed.root_entries, ""),
    ]
    seen_names: dict[int, set[bytes]] = {}

    while pending:
        dir_head, parent_head, sink, dir_display = pending.pop(0)
        is_root = dir_head == ROOT_PSEUDO_CLUSTER
        if not is_root:
            if dir_head in seen_dir_heads:
                raise DirectoryCycleError(
                    f"directory cluster {dir_head} is reachable from two "
                    "parents (directory graph contains a cycle)",
                    cluster=dir_head,
                )
            seen_dir_heads.add(dir_head)
        local_entries: list[Entry] = []
        names_here: set[bytes] = set()
        terminated = False
        for raw, offset in _iter_dir_slots(f, geo, fat, dir_head):
            if raw[DIR_NAME] == 0x00:
                terminated = True
                break
            entry = _parse_entry(raw, offset, dir_head, dir_display)
            if entry is None:
                continue
            if entry.name_field in names_here and entry.name not in (".", ".."):
                raise DirectoryError(
                    f"duplicate name {entry.name!r} inside directory "
                    f"{dir_display or '/'}",
                    offset=offset,
                )
            names_here.add(entry.name_field)
            local_entries.append(entry)

        if not is_root:
            _check_dot_entries(local_entries, dir_head, parent_head, False)
        else:
            for e in local_entries:
                if e.name in (".", ".."):
                    raise DirectoryError(
                        "root directory must not contain '.' or '..' entries",
                        offset=e.entry_offset,
                    )

        for entry in local_entries:
            if entry.name in (".", ".."):
                if entry.dot_offset is None and entry.name == ".":
                    entry.dot_offset = entry.entry_offset
                continue
            if entry.is_volume_label:
                if not is_root:
                    raise DirectoryError(
                        "volume label entries are only legal in the root "
                        "directory",
                        offset=entry.entry_offset,
                    )
                if parsed.volume_label is not None:
                    raise DirectoryError(
                        "duplicate volume label entry",
                        offset=entry.entry_offset,
                    )
                parsed.volume_label = entry
                sink.append(entry)
                continue

            sink.append(entry)
            parsed.all_entries.append(entry)

            if entry.is_dir:
                if entry.first_cluster == 0:
                    raise DirectoryError(
                        f"subdirectory {entry.name!r} has a zero first cluster",
                        offset=entry.entry_offset + DIR_FST_CLUS_LO,
                    )
                # dot/dotdot offsets are filled in after the tree walk
                entry.dot_offset = None
                entry.dotdot_offset = None
                pending.append((
                    entry.first_cluster,
                    dir_head,
                    entry.children,
                    f"{dir_display}/{entry.name}" if dir_display else entry.name,
                ))
            else:
                if entry.first_cluster == 0 and entry.file_size != 0:
                    raise LengthMismatchError(
                        f"file {entry.name!r} has size {entry.file_size} but a "
                        "zero first cluster",
                        offset=entry.entry_offset + DIR_FILE_SIZE,
                    )

        seen_names[dir_head] = names_here

    # Remember dot/dotdot offsets on directory entries themselves.
    for entry in parsed.all_entries:
        if not entry.is_dir:
            continue
        for raw, offset in _iter_dir_slots(f, geo, fat, entry.first_cluster):
            if raw[DIR_NAME] in (0x00, G.FREE_ENTRY_ORD):
                if raw[DIR_NAME] == 0x00:
                    break
                continue
            if raw[DIR_NAME:DIR_NAME + 11] == b".          ":
                entry.dot_offset = offset
            elif raw[DIR_NAME:DIR_NAME + 11] == b"..         ":
                entry.dotdot_offset = offset
            else:
                break  # dot entries always come first
        if entry.dot_offset is None or entry.dotdot_offset is None:
            raise DirectoryError(
                f"directory {entry.name!r} at cluster {entry.first_cluster} "
                "is missing an on-disk '.' or '..' slot",
                cluster=entry.first_cluster,
            )

    # Walk every chain, check cross links and build ownership map.
    for entry in parsed.all_entries:
        if entry.first_cluster == 0:
            continue
        if entry.first_cluster in parsed.entries_by_head:
            raise CrossLinkError(
                f"cluster {entry.first_cluster} is the first cluster of both "
                f"{parsed.entries_by_head[entry.first_cluster].name!r} and "
                f"{entry.name!r}",
                cluster=entry.first_cluster,
            )
        chain = list(walk_chain(fat, entry.first_cluster, geo))
        parsed.chains[entry.first_cluster] = chain
        parsed.entries_by_head[entry.first_cluster] = entry
        for cluster in chain:
            if cluster in parsed.owners:
                other = parsed.entries_by_head.get(
                    parsed.owners[cluster],
                )
                other_name = other.name if other else f"chain {parsed.owners[cluster]}"
                raise CrossLinkError(
                    f"cluster {cluster} is shared between {other_name!r} and "
                    f"{entry.name!r}",
                    cluster=cluster,
                )
            parsed.owners[cluster] = entry.first_cluster

    # File length vs. cluster count.
    for entry in parsed.all_entries:
        if entry.is_dir or entry.first_cluster == 0:
            continue
        chain = parsed.chains[entry.first_cluster]
        needed = max(1, (entry.file_size + geo.bytes_per_cluster - 1)
                     // geo.bytes_per_cluster)
        if entry.file_size == 0:
            needed = 0
        if len(chain) != needed:
            raise LengthMismatchError(
                f"file {entry.name!r} size {entry.file_size} needs {needed} "
                f"cluster(s) but its FAT chain has {len(chain)}",
                cluster=entry.first_cluster,
            )

    # Orphans, bad clusters and stray reserved markers.
    for cluster in range(FIRST_DATA_CLUSTER, geo.max_cluster + 1):
        value = fat[cluster]
        if value == FAT_BAD:
            parsed.bad_clusters.append(cluster)
            continue
        if cluster in parsed.owners:
            continue
        if value == FAT_FREE:
            continue
        if FAT_RESERVED_MIN <= value < FAT_EOC_MIN:
            raise BadClusterError(
                f"cluster {cluster} holds reserved FAT value 0x{value:04X}",
                cluster=cluster,
            )
        # Reachable-value FAT entry that no directory references: orphan.
        parsed.orphan_clusters.append(cluster)
    if parsed.orphan_clusters:
        first = parsed.orphan_clusters[0]
        raise OrphanClusterError(
            f"{len(parsed.orphan_clusters)} orphan cluster(s) with no "
            f"directory entry; first is cluster {first}",
            cluster=first,
        )

    return parsed
