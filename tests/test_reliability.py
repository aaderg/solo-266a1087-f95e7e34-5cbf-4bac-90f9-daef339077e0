"""Crash-consistency and bounded-memory tests."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import tracemalloc
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.fat16.builder import ImageBuilder
from app.fat16.editor import COPY_CHUNK, FatEditor
from app.fat16.geometry import FAT_FREE, FIRST_DATA_CLUSTER
from app.fat16.parser import parse_image
from app.fat16.store import DiskStore

BPS, SPC = 512, 2


def payload(seed: str, size: int) -> bytes:
    out, i = bytearray(), 0
    while len(out) < size:
        out.extend(hashlib.sha256(f"{seed}-{i}".encode()).digest())
        i += 1
    return bytes(out[:size])


class CrashConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store_dir = os.path.join(self.tmp, "store")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_disk(self, sectors: int) -> bytes:
        b = ImageBuilder(sectors, BPS, SPC)
        b.add_file(b"FILLER1 TXT", payload("f1", b.bpc * 6))
        b.add_file(b"KEEP    DAT", payload("keep", b.bpc * 4 + 31))
        b.add_file(b"FILLER2 TXT", payload("f2", b.bpc * 5))
        item = b.remove_listing(b"FILLER1 TXT")
        b.free_chain(item["head"])
        item = b.remove_listing(b"FILLER2 TXT")
        b.free_chain(item["head"])
        return b.build()

    def test_hard_stop_mid_transaction_exposes_only_before_state(self):
        image = self._make_disk(16384)
        store = DiskStore(self.store_dir)
        store.import_image("d", _BytesReader(image), len(image))
        before_path = os.path.join(self.store_dir, "d.img")
        before_bytes = open(before_path, "rb").read()

        h, editor, parsed = store.open_editor("d")
        editor.begin()
        # perform a compaction (many cluster moves), then crash WITHOUT commit:
        # a SIGKILL would close every file descriptor at process exit while
        # leaving the unlinked-not-yet-replaced scratch file on the volume.
        editor.compact()
        tmp_left = editor.tmp_path
        editor.f.close()  # OS reclaims the descriptor on a real hard stop
        editor.f = None

        # a brand new store instance mimics a process restart
        store2 = DiskStore(self.store_dir)
        # the temp scratch file must have been cleaned on restart
        leftovers = [
            n for n in os.listdir(self.store_dir) if n.startswith(".fat16-tx-")
        ]
        self.assertEqual(leftovers, [])
        self.assertFalse(os.path.exists(tmp_left))
        # the published image is byte-identical to the pre-transaction state
        after_bytes = open(before_path, "rb").read()
        self.assertEqual(after_bytes, before_bytes)
        # and it still validates cleanly
        with open(before_path, "rb") as f:
            parse_image(f, os.path.getsize(before_path))

    def test_commit_is_atomic_and_revalidates(self):
        image = self._make_disk(16384)
        store = DiskStore(self.store_dir)
        store.import_image("d", _BytesReader(image), len(image))
        h, editor, _ = store.open_editor("d")
        data = payload("new", editor.geo.bytes_per_cluster * 3)
        pos = 0

        def rd(n):
            nonlocal pos
            chunk = data[pos:pos + n]
            pos += len(chunk)
            return chunk

        with h.lock.write_lock():
            editor.begin()
            editor.write_file(["NEW.DAT"], rd, len(data), contiguous=True)
            editor.commit()
        # no temp files remain and the image validates
        self.assertEqual(
            [n for n in os.listdir(self.store_dir) if n.startswith(".")], []
        )
        h2, parsed2 = store.parse("d")
        entry = parsed2.resolve(["NEW.DAT"])
        self.assertEqual(entry.file_size, len(data))

    def test_invalid_import_leaves_existing_disk_and_service_intact(self):
        good = self._make_disk(16384)
        store = DiskStore(self.store_dir)
        store.import_image("d", _BytesReader(good), len(good))
        # build a corrupt image (truncate) and try to overwrite
        bad = good[:-1000]
        from app.fat16.errors import FatError
        with self.assertRaises(FatError):
            store.import_image("d", _BytesReader(bad), len(bad), overwrite=True)
        self.assertEqual(
            open(os.path.join(self.store_dir, "d.img"), "rb").read(), good
        )
        # store remains usable: listing still works, no temp leftovers
        self.assertEqual([d["name"] for d in store.list_disks()], ["d"])
        self.assertEqual(
            [n for n in os.listdir(self.store_dir) if n.startswith(".")], []
        )


class CardReliabilityTests(unittest.TestCase):
    """Card imports/exports/resizes keep the same crash/memory guarantees."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store_dir = os.path.join(self.tmp, "store")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _card(self) -> bytes:
        from app.fat16.builder import CardBuilder
        card = CardBuilder(65536)
        card.add_fat_content(
            lambda b: b.add_file(b"KEEP    BIN", payload("keep", b.bpc * 3)),
        )
        return card.build()

    def test_card_hard_stop_mid_resize_keeps_before_state(self):
        from app.fat16.resize import plan_resize
        image = self._card()
        store = DiskStore(self.store_dir)
        store.import_image("card", _BytesReader(image), len(image))
        path = os.path.join(self.store_dir, "card.img")
        before = open(path, "rb").read()

        h, editor, parsed = store.open_editor("card")
        plan = plan_resize(parsed, parsed.geo.total_sectors + 4096)
        editor.begin()
        from app.fat16 import resize as resize_mod
        resize_mod._apply(editor, plan)
        # simulate a hard stop: drop the descriptor, keep the scratch file
        editor.f.flush()
        editor.f.close()
        editor.f = None
        store2 = DiskStore(self.store_dir)
        self.assertEqual(
            [n for n in os.listdir(self.store_dir) if n.startswith(".fat16-")],
            [],
        )
        self.assertEqual(open(path, "rb").read(), before)
        with open(path, "rb") as f:
            DiskStore.parse_container(path)

    def test_card_export_during_writes_is_never_torn(self):
        import threading
        image = self._card()
        store = DiskStore(self.store_dir)
        store.import_image("card", _BytesReader(image), len(image))
        errors: list[Exception] = []

        def writer():
            try:
                for i in range(4):
                    h, editor, _ = store.open_editor("card")
                    data = payload(f"w{i}", 700)
                    pos = {"p": 0}

                    def rd(n):
                        chunk = data[pos["p"]:pos["p"] + n]
                        pos["p"] += len(chunk)
                        return chunk

                    with h.lock.write_lock():
                        editor.begin()
                        editor.write_file(
                            [f"W{i}.TXT".encode().decode()], rd, len(data),
                            False,
                        )
                        editor.commit()
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        def reader():
            try:
                for _ in range(4):
                    h, f, size = store.export_stream("card")
                    try:
                        blob = f.read()
                    finally:
                        f.close()
                        h.lock.release_read()
                    from app.fat16.store import parse_container_file
                    import io
                    parse_container_file(io.BytesIO(blob), len(blob))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=writer), threading.Thread(
            target=reader)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        self.assertFalse(errors)

    def test_card_export_memory_flat(self):
        # Same FAT16 cluster count, cards twice as large: the card tail is
        # streamed, so extra card bytes must cost no additional memory.
        from app.fat16.builder import CardBuilder
        results = {}
        for size in (65536, 131072):
            card = CardBuilder(size)
            card.add_fat_content(
                lambda b: b.add_file(b"A       TXT", payload("a", b.bpc)),
            )
            image = card.build()
            path = os.path.join(self.tmp, f"m{size}.img")
            with open(path, "wb") as f:
                f.write(image)
            with open(path, "rb") as f:
                parsed = DiskStore.parse_container(path)
            ed = FatEditor(path, parsed, base=parsed.base_offset,
                           validator=DiskStore._validator_for(path))
            tracemalloc.start()
            ed.begin()
            base_mem, _ = tracemalloc.get_traced_memory()
            total = 0
            chunk = ed.f.read(64 * 1024)
            while chunk:
                total += len(chunk)
                chunk = ed.f.read(64 * 1024)
            _, peak = tracemalloc.get_traced_memory()
            ed.rollback()
            tracemalloc.stop()
            results[size] = (peak - base_mem, total)
        (small, (small_peak, _)), (big, (big_peak, big_total)) = sorted(
            results.items(),
        )
        self.assertGreater(big_total, small)
        self.assertLess(
            big_peak, small_peak + 256 * 1024,
            "card transaction memory scaled with card byte length",
        )


class BoundedMemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "big.img")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fragmented_image(self, sectors: int, spc: int = SPC) -> bytes:
        b = ImageBuilder(sectors, BPS, spc)
        # alternate filler and kept files to create many small free holes
        for i in range(40):
            b.add_file(
                f"F{i:<7d}TXT".encode()[:11].ljust(11, b" "),
                payload(f"f{i}", b.bpc * 2),
            )
        for i in range(40):
            name = f"F{i:<7d}TXT".encode()[:11].ljust(11, b" ")
            item = b.remove_listing(name)
            b.free_chain(item["head"])
        b.add_file(b"SURVIVE TXT", payload("sv", b.bpc * 3 + 9))
        return b.build()

    def test_compaction_peak_memory_flat_across_image_sizes(self):
        # The only metadata that legitimately grows is the per-cluster FAT.
        # Cluster *payloads* (the dominant part of a big disk) must move in
        # fixed-size chunks, so peak scratch memory tracks the cluster count,
        # not the image byte length. We compare two equal-cluster-count disks
        # whose image sizes differ: extra bytes must cost ~zero extra memory.
        peaks = {}
        # same cluster count (~8143), but 1 KiB vs 2 KiB clusters -> 2x image
        for spc, sectors in ((2, 16384), (4, 32669)):
            image = self._fragmented_image(sectors, spc)
            with open(self.path, "wb") as f:
                f.write(image)
            with open(self.path, "rb") as f:
                parsed = parse_image(f, len(image))
            ed = FatEditor(self.path, parsed)
            tracemalloc.start()
            ed.begin()
            base, _ = tracemalloc.get_traced_memory()
            ed.compact()
            _, peak = tracemalloc.get_traced_memory()
            ed.rollback()
            tracemalloc.stop()
            peaks[len(image)] = (peak - base, parsed.geo.total_clusters)
        (small_img, (small_peak, small_clusters)), (
            big_img, (big_peak, big_clusters),
        ) = sorted(peaks.items())
        self.assertEqual(small_clusters, big_clusters)
        self.assertAlmostEqual(big_img / small_img, 2.0, delta=0.05)
        # a ~2x larger image with the same cluster count adds no FAT entries;
        # allow interpreter noise but forbid any image-sized allocation
        self.assertLess(
            big_peak, small_peak + 512 * 1024,
            "compaction scratch memory scaled with image byte length",
        )

    def test_parsing_peak_memory_flat_across_image_sizes(self):
        results = {}
        for spc, sectors in ((2, 16384), (4, 32669)):
            image = self._fragmented_image(sectors, spc)
            tracemalloc.start()
            parsed = parse_image(_BytesReader(image), len(image))
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            results[len(image)] = (peak, parsed.geo.total_clusters)
        (small_img, (small_peak, small_clusters)), (
            big_img, (big_peak, big_clusters),
        ) = sorted(results.items())
        self.assertEqual(small_clusters, big_clusters)
        self.assertAlmostEqual(big_img / small_img, 2.0, delta=0.05)
        # doubling image bytes while cluster count is constant must not add a
        # proportional amount of memory (no image-sized content buffer)
        self.assertLess(
            big_peak, small_peak + 512 * 1024,
            "parser memory scaled with image byte length rather than clusters",
        )


class _BytesReader:
    def __init__(self, data: bytes):
        self._buf = data
        self._pos = 0

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            self._pos = offset
        elif whence == 1:
            self._pos += offset
        else:
            self._pos = len(self._buf) + offset
        return self._pos

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            n = len(self._buf) - self._pos
        chunk = self._buf[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk


if __name__ == "__main__":
    unittest.main(verbosity=2)
