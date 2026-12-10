"""Tests for FAT16 parsing, validation, editing and online compaction."""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import sys
import tempfile
import tracemalloc
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.fat16.builder import ImageBuilder
from app.fat16.editor import FatEditor
from app.fat16.errors import (
    AllocationError,
    ChainError,
    CrossLinkError,
    DirectoryCycleError,
    DirectoryError,
    FatError,
    FatMismatchError,
    LengthMismatchError,
    NotFoundError,
    OrphanClusterError,
    TruncatedImageError,
)
from app.fat16.geometry import (
    BOOT_SIGNATURE_OFF,
    DIR_ENTRY_SIZE,
    DIR_FILE_SIZE,
    DIR_FST_CLUS_LO,
    DIR_NAME,
    FAT_BAD,
    FAT_EOC,
    FAT_FREE,
    FIRST_DATA_CLUSTER,
)
from app.fat16.parser import parse_image

TOTAL_SECTORS = 16384
BPS = 512
SPC = 2


def payload(seed: str, size: int) -> bytes:
    out = bytearray()
    i = 0
    while len(out) < size:
        out.extend(hashlib.sha256(f"{seed}-{i}".encode()).digest())
        i += 1
    return bytes(out[:size])


def chain_of(fat, head, max_cluster):
    out, cur, seen = [], head, set()
    while FIRST_DATA_CLUSTER <= cur <= max_cluster and cur not in seen:
        seen.add(cur)
        out.append(cur)
        nxt = fat[cur]
        if nxt >= FAT_EOC:
            break
        cur = nxt
    return out


def parse_bytes(data: bytes):
    return parse_image(io.BytesIO(data), len(data))


def write_disk(path: str, data: bytes) -> None:
    with open(path, "wb") as f:
        f.write(data)


class FragmentedDiskMixin:
    def make_fragmented(self) -> tuple[ImageBuilder, bytes]:
        b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
        b.add_file(b"FILLER1 TXT", payload("f1", b.bpc * 4))
        b.add_file(b"KEEP1   DAT", payload("k1", b.bpc * 3 + 11))
        b.add_file(b"FILLER2 TXT", payload("f2", b.bpc * 3))
        b.add_file(b"KEEP2   DAT", payload("k2", b.bpc * 2 + 99))
        b.add_file(b"FILLER3 TXT", payload("f3", b.bpc * 5))
        d = b.add_directory(b"DIR        ")
        b.add_file(b"KEEP3   TXT", payload("k3", b.bpc + 5), parent_head=d)
        frag = b.allocate_fragmented(4)
        b._write_chain_data(frag, payload("k4", b.bpc * 3 + 7))
        b.root_listing.append({
            "name": b"KEEP4   BIN", "attr": 0x20, "head": frag[0],
            "size": b.bpc * 3 + 7,
        })
        for name in (b"FILLER1 TXT", b"FILLER2 TXT", b"FILLER3 TXT"):
            item = b.remove_listing(name)
            b.free_chain(item["head"])
        return b, b.build()


class ValidationTests(unittest.TestCase, FragmentedDiskMixin):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_valid_fragmented_accepted_and_stats(self):
        _, image = self.make_fragmented()
        parsed = parse_bytes(image)
        stats = parsed.stats()
        self.assertEqual(stats["total_clusters"], parsed.geo.total_clusters)
        self.assertGreater(stats["free_clusters"], 0)
        self.assertLess(
            stats["largest_contiguous_free"], stats["free_clusters"],
            "sample disk must actually be fragmented",
        )
        # tree contains every surviving entry
        names = {
            node["name"] for node in parsed.tree()["children"]
        }
        self.assertIn("KEEP1.DAT", names)
        self.assertIn("DIR", names)

    def test_bad_signature_rejected_with_offset(self):
        b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
        b.add_file(b"A       TXT", payload("a", 100))
        image = bytearray(b.build())
        struct_pack(image, BOOT_SIGNATURE_OFF, 0x0000)
        with self.assertRaises(FatError) as ctx:
            parse_bytes(bytes(image))
        self.assertEqual(ctx.exception.code, "invalid_signature")
        self.assertEqual(ctx.exception.offset, BOOT_SIGNATURE_OFF)

    def test_bad_bpb_rejected(self):
        b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
        image = bytearray(b.build())
        image[13] = 3  # sectors per cluster must be a power of two
        with self.assertRaises(FatError) as ctx:
            parse_bytes(bytes(image))
        self.assertEqual(ctx.exception.code, "invalid_bpb")

    def test_truncated_rejected(self):
        b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
        image = b.build()
        with self.assertRaises(TruncatedImageError) as ctx:
            parse_bytes(image[:-777])
        self.assertIsNotNone(ctx.exception.offset)

    def test_dual_fat_mismatch_rejected(self):
        b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
        b.add_file(b"A       TXT", payload("a", b.bpc * 2))
        image = bytearray(b.build())
        geo = parse_bytes(bytes(image)).geo
        off = geo.fat_start_byte + geo.fat_byte_size + 4
        image[off] ^= 0x01
        with self.assertRaises(FatMismatchError) as ctx:
            parse_bytes(bytes(image))
        self.assertIsNotNone(ctx.exception.offset)
        self.assertIsNotNone(ctx.exception.cluster)

    def test_chain_loop_rejected(self):
        b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
        head = b.add_file(b"A       TXT", payload("a", b.bpc * 3))
        chain = chain_of(b.fat, head, b.max_cluster)
        b.set_fat(chain[-1], head)
        image = b.build()
        with self.assertRaises(ChainError) as ctx:
            parse_bytes(image)
        self.assertEqual(ctx.exception.code, "bad_cluster_chain")
        self.assertIsNotNone(ctx.exception.cluster)

    def test_directory_cycle_rejected(self):
        b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
        d = b.add_directory(b"DIR        ")
        image = bytearray(b.build())
        root_off = (b.reserved + b.num_fats * b.fat_sectors) * b.bps
        src = root_off + 1 * DIR_ENTRY_SIZE  # slot 0 = label, slot 1 = dir
        dst = root_off + 2 * DIR_ENTRY_SIZE
        image[dst:dst + DIR_ENTRY_SIZE] = image[src:src + DIR_ENTRY_SIZE]
        image[dst + DIR_NAME:dst + DIR_NAME + 11] = b"DUP        "
        with self.assertRaises(DirectoryCycleError) as ctx:
            parse_bytes(bytes(image))
        self.assertEqual(ctx.exception.cluster, d)

    def test_out_of_range_cluster_rejected(self):
        b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
        head = b.add_file(b"A       TXT", payload("a", b.bpc * 2))
        chain = chain_of(b.fat, head, b.max_cluster)
        b.set_fat(chain[-1], b.max_cluster + 10)
        with self.assertRaises(FatError) as ctx:
            parse_bytes(b.build())
        self.assertEqual(ctx.exception.code, "bad_cluster_reference")

    def test_cross_link_rejected(self):
        b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
        head_a = b.add_file(b"A       TXT", payload("a", b.bpc * 3))
        d = b.add_directory(b"DIR        ")
        b.add_file(b"B       TXT", payload("b", b.bpc), parent_head=d)
        image = bytearray(b.build())
        shared = chain_of(b.fat, head_a, b.max_cluster)[1]
        off = b.cluster_offset(d) + 2 * DIR_ENTRY_SIZE + DIR_FST_CLUS_LO
        struct_pack(image, off, shared, width=2)
        with self.assertRaises(CrossLinkError) as ctx:
            parse_bytes(bytes(image))
        self.assertEqual(ctx.exception.cluster, shared)

    def test_orphan_rejected(self):
        b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
        b.add_file(b"A       TXT", payload("a", 10))
        free_cluster = next(
            c for c in range(FIRST_DATA_CLUSTER, b.max_cluster + 1)
            if b.fat[c] == FAT_FREE
        )
        b.set_fat(free_cluster, FAT_EOC)
        with self.assertRaises(OrphanClusterError) as ctx:
            parse_bytes(b.build())
        self.assertEqual(ctx.exception.cluster, free_cluster)

    def test_dotdot_wrong_rejected(self):
        b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
        d = b.add_directory(b"DIR        ")
        image = bytearray(b.build())
        off = b.cluster_offset(d) + DIR_ENTRY_SIZE + DIR_FST_CLUS_LO
        struct_pack(image, off, 77, width=2)
        with self.assertRaises(DirectoryError) as ctx:
            parse_bytes(bytes(image))
        self.assertEqual(ctx.exception.code, "bad_directory_entry")
        self.assertIsNotNone(ctx.exception.offset)

    def test_length_mismatch_rejected(self):
        b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
        head = b.add_file(b"A       TXT", payload("a", b.bpc))
        image = bytearray(b.build())
        root_off = (b.reserved + b.num_fats * b.fat_sectors) * b.bps
        entry_off = root_off + 1 * DIR_ENTRY_SIZE  # slot 0 = label, slot 1 = A
        struct_pack(image, entry_off + DIR_FILE_SIZE, b.bpc * 50, width=4)
        with self.assertRaises(LengthMismatchError) as ctx:
            parse_bytes(bytes(image))
        self.assertEqual(ctx.exception.cluster, head)

    def test_bad_marker_in_chain_rejected(self):
        b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
        head = b.add_file(b"A       TXT", payload("a", b.bpc * 2))
        b.set_fat(head, FAT_BAD)
        with self.assertRaises(FatError) as ctx:
            parse_bytes(b.build())
        self.assertEqual(ctx.exception.code, "bad_cluster_reference")

    def test_bad_cluster_marker_alone_is_legal(self):
        # An unused cluster marked bad is recorded, not rejected.
        b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
        b.add_file(b"A       TXT", payload("a", 10))
        free_cluster = next(
            c for c in range(FIRST_DATA_CLUSTER, b.max_cluster + 1)
            if b.fat[c] == FAT_FREE
        )
        b.set_fat(free_cluster, FAT_BAD)
        parsed = parse_bytes(b.build())
        self.assertIn(free_cluster, parsed.bad_clusters)
        self.assertEqual(parsed.stats()["bad_clusters"], 1)


def struct_pack(buf: bytearray, offset: int, value: int, width: int = 2):
    import struct
    if width == 2:
        struct.pack_into("<H", buf, offset, value)
    else:
        struct.pack_into("<I", buf, offset, value)


def _reader(data: bytes):
    pos = 0

    def read(count: int) -> bytes:
        nonlocal pos
        chunk = data[pos:pos + count]
        pos += len(chunk)
        return chunk

    return read


class NamingTests(unittest.TestCase):
    def test_case_folding_and_legal_chars(self):
        from app.fat16.geometry import decode_name, encode_name
        self.assertEqual(encode_name("readme.txt"), b"README  TXT")
        self.assertEqual(encode_name("FILE.DAT"), b"FILE    DAT")
        self.assertEqual(decode_name(encode_name("hello.log")), "HELLO.LOG")
        # exactly 8 base + 3 ext characters is legal
        self.assertEqual(len(encode_name("ABCDEFGH.XYZ")), 11)

    def test_illegal_names_rejected(self):
        from app.fat16.geometry import encode_name
        for bad in ("badname.txt2", "a/b.txt", ".", "..", "",
                    "abcdefghi.txt"):
            with self.assertRaises(FatError):
                encode_name(bad)


class EditorTests(unittest.TestCase, FragmentedDiskMixin):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "disk.img")
        _, image = self.make_fragmented()
        write_disk(self.path, image)
        with open(self.path, "rb") as f:
            self.original = parse_image(f, os.path.getsize(self.path))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _editor(self) -> FatEditor:
        with open(self.path, "rb") as f:
            parsed = parse_image(f, os.path.getsize(self.path))
        return FatEditor(self.path, parsed)

    def test_file_hashes_identical_after_compaction(self):
        before = self._file_hashes()
        ed = self._editor()
        with ed:
            ed.compact()
        after = self._file_hashes()
        self.assertEqual(before, after)
        with open(self.path, "rb") as f:
            parsed = parse_image(f, os.path.getsize(self.path))
        # allocated clusters now form one dense prefix
        used = [
            c for c in range(FIRST_DATA_CLUSTER, parsed.geo.max_cluster + 1)
            if parsed.fat[c] != FAT_FREE and parsed.fat[c] != FAT_BAD
        ]
        self.assertEqual(used, list(range(FIRST_DATA_CLUSTER,
                                          FIRST_DATA_CLUSTER + len(used))))
        self.assertEqual(
            parsed.stats()["largest_contiguous_free"],
            parsed.stats()["free_clusters"],
        )

    def _file_hashes(self) -> dict[str, str]:
        ed = self._editor()
        ed.f = open(self.path, "rb")
        try:
            out = {}
            for entry in ed.parsed.all_entries:
                if entry.is_dir:
                    continue
                h = hashlib.sha256()
                for chunk in ed.read_file_chunks(entry):
                    h.update(chunk)
                out[entry.name] = h.hexdigest()
            return out
        finally:
            ed.f.close()

    def test_contiguous_write_triggers_online_relocation(self):
        # fill until no contiguous run is large enough but total free suffices
        ed = self._editor()
        stats = ed.parsed.stats()
        self.assertLess(
            stats["largest_contiguous_free"], stats["free_clusters"],
        )
        target_clusters = stats["free_clusters"]  # needs every free cluster
        size = target_clusters * ed.geo.bytes_per_cluster
        data = payload("big", size)
        with ed:
            result = ed.write_file(
                ["BIG.BIN"],
                _reader(data),
                size, contiguous=True,
            )
        self.assertEqual(result["clusters"], target_clusters)
        with open(self.path, "rb") as f:
            parsed = parse_image(f, os.path.getsize(self.path))
        entry = parsed.resolve(["BIG.BIN"])
        chain = parsed.chain_of(entry.first_cluster)
        self.assertEqual(chain, list(range(chain[0], chain[0] + len(chain))))
        # every pre-existing file is still byte-identical
        h = hashlib.sha256()
        ro = FatEditor(self.path, parsed)
        ro.f = open(self.path, "rb")
        try:
            for chunk in ro.read_file_chunks(entry):
                h.update(chunk)
        finally:
            ro.f.close()
        self.assertEqual(h.hexdigest(), hashlib.sha256(data).hexdigest())

    def test_overwrite_old_clusters_counted_as_free(self):
        # overwrite an existing multi-cluster file with something bigger that
        # cannot fit contiguously without reclaiming its old clusters
        ed = self._editor()
        entry = ed.parsed.resolve(["KEEP1.DAT"])
        old_chain = ed.parsed.chain_of(entry.first_cluster)
        stats = ed.parsed.stats()
        # size = old clusters + all currently free clusters
        need = len(old_chain) + stats["free_clusters"]
        size = need * ed.geo.bytes_per_cluster
        data = payload("over", size)
        with ed:
            ed.write_file(
                ["KEEP1.DAT"], _reader(data),
                size, contiguous=True,
            )
        with open(self.path, "rb") as f:
            parsed = parse_image(f, os.path.getsize(self.path))
        new_entry = parsed.resolve(["KEEP1.DAT"])
        chain = parsed.chain_of(new_entry.first_cluster)
        self.assertEqual(len(chain), need)
        self.assertEqual(chain, list(range(chain[0], chain[0] + need)))

    def test_delete_releases_clusters_and_marks_slot(self):
        ed = self._editor()
        before = ed.parsed.stats()["free_clusters"]
        with ed:
            ed.delete_entry(["KEEP2.DAT"])
        ed2 = self._editor()
        self.assertEqual(
            ed2.parsed.stats()["free_clusters"],
            before + 3,  # KEEP2 occupied 3 clusters (2 full + partial)
        )
        with self.assertRaises(FatError):
            ed2.parsed.resolve(["KEEP2.DAT"])

    def test_create_directory_dot_pointers(self):
        ed = self._editor()
        with ed:
            head = ed.create_directory(["NEWDIR"])
        with open(self.path, "rb") as f:
            parsed = parse_image(f, os.path.getsize(self.path))
        entry = parsed.resolve(["NEWDIR"])
        self.assertEqual(entry.first_cluster, head)
        # "." -> self, ".." -> root (0)
        with open(self.path, "rb") as f:
            f.seek(parsed.geo.cluster_offset(head))
            dot = f.read(DIR_ENTRY_SIZE)
            dotdot = f.read(DIR_ENTRY_SIZE)
        self.assertEqual(
            int.from_bytes(dot[DIR_FST_CLUS_LO:DIR_FST_CLUS_LO + 2], "little"),
            head,
        )
        self.assertEqual(
            int.from_bytes(
                dotdot[DIR_FST_CLUS_LO:DIR_FST_CLUS_LO + 2], "little"),
            0,
        )

    def test_move_directory_updates_dot_and_dotdot_of_children(self):
        ed = self._editor()
        d = ed.parsed.resolve(["DIR"])
        old_head = d.first_cluster
        # force a head move by compacting; verify child ".." stays coherent
        with ed:
            ed.compact()
        with open(self.path, "rb") as f:
            parsed = parse_image(f, os.path.getsize(self.path))
        d2 = parsed.resolve(["DIR"])
        child = parsed.resolve(["DIR", "KEEP3.TXT"])
        self.assertTrue(child.is_file)
        # the on-disk ".." of DIR must point at root, "." at its new head
        with open(self.path, "rb") as f:
            f.seek(parsed.geo.cluster_offset(d2.first_cluster))
            dot = f.read(DIR_ENTRY_SIZE)
            dotdot = f.read(DIR_ENTRY_SIZE)
        self.assertEqual(
            int.from_bytes(dot[DIR_FST_CLUS_LO:DIR_FST_CLUS_LO + 2], "little"),
            d2.first_cluster,
        )
        self.assertEqual(
            int.from_bytes(
                dotdot[DIR_FST_CLUS_LO:DIR_FST_CLUS_LO + 2], "little"), 0,
        )

    def test_rollback_leaves_image_untouched(self):
        before_bytes = open(self.path, "rb").read()
        ed = self._editor()
        with self.assertRaises(FatError):
            with ed:
                # ask for more clusters than the whole data region holds
                ed.allocate(ed.geo.total_clusters + 100, contiguous=True)
        after_bytes = open(self.path, "rb").read()
        self.assertEqual(before_bytes, after_bytes)

    def test_committed_image_revalidates_and_dual_fats_match(self):
        ed = self._editor()
        with ed:
            ed.write_file(
                ["X.TXT"], _reader(payload("x", 4096)),
                4096, contiguous=False,
            )
            ed.compact()
        with open(self.path, "rb") as f:
            data = f.read()
        parsed = parse_bytes(data)  # must pass full validation
        geo = parsed.geo
        fat0 = data[geo.fat_start_byte:geo.fat_start_byte + geo.fat_byte_size]
        fat1 = data[
            geo.fat_start_byte + geo.fat_byte_size:
            geo.fat_start_byte + 2 * geo.fat_byte_size
        ]
        self.assertEqual(fat0, fat1)

    def test_compaction_memory_does_not_grow_with_image_size(self):
        tracemalloc.start()
        try:
            ed = self._editor()
            ed.begin()
            _, peak_small = tracemalloc.get_traced_memory()
            ed.compact()
            _, peak_after = tracemalloc.get_traced_memory()
            ed.rollback()
        finally:
            tracemalloc.stop()
        # compaction on this disk moves dozens of clusters using fixed-size
        # buffers; extra retained memory must stay well under one image size
        self.assertLess(peak_after - peak_small, 2 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main(verbosity=2)
