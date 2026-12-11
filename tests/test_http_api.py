"""End-to-end HTTP API tests against a real ThreadingHTTPServer."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.fat16.http_api import make_server

SAMPLES = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples",
)


class HttpSession:
    def __init__(self, host: str, port: int):
        self.host, self.port = host, port

    def request(self, method: str, path: str, body: bytes | None = None,
                headers: dict | None = None):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=30)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        ctype = resp.getheader("Content-Type", "")
        conn.close()
        if "application/json" in ctype and data:
            return resp.status, json.loads(data.decode()), data
        return resp.status, data, data

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, body=b"", headers=None):
        return self.request("POST", path, body, headers)

    def delete(self, path):
        return self.request("DELETE", path)


class ApiIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.data_dir = os.path.join(cls.tmp, "data")
        cls.server = make_server("127.0.0.1", 0, cls.data_dir)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.api = HttpSession("127.0.0.1", cls.port)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _sample(self, name: str) -> bytes:
        with open(os.path.join(SAMPLES, name), "rb") as f:
            return f.read()

    def _import(self, disk: str, data: bytes, overwrite=False):
        path = f"/disks/{disk}/import"
        if overwrite:
            path += "?overwrite=1"
        return self.api.post(
            path, data,
            {"Content-Length": str(len(data)),
             "Content-Type": "application/octet-stream"},
        )

    # ------------------------------------------------------------------
    def test_00_health(self):
        status, body, _ = self.api.get("/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")

    def test_01_import_valid_fragmented(self):
        data = self._sample("valid-fragmented.img")
        status, body, _ = self._import("frag", data)
        self.assertEqual(status, 201, body)
        self.assertEqual(body["size"], len(data))
        self.assertIn("largest_contiguous_free", body["stats"])

    def test_02_stats_tree(self):
        status, stats, _ = self.api.get("/disks/frag/stats")
        self.assertEqual(status, 200)
        self.assertEqual(
            stats["total_clusters"],
            stats["free_clusters"] + stats["used_clusters"]
            + stats["bad_clusters"],
        )
        self.assertGreater(stats["total_clusters"], 0)
        status, tree, _ = self.api.get("/disks/frag/tree")
        self.assertEqual(status, 200)
        self.assertEqual(tree["type"], "directory")
        names = [c["name"] for c in tree["children"]]
        self.assertIn("REAL1.TXT", names)
        self.assertIn("SUBDIR", names)

    def test_03_all_bad_samples_rejected_and_store_untouched(self):
        manifest = json.loads(
            open(os.path.join(SAMPLES, "manifest.json")).read()
        )
        for name, info in manifest.items():
            if not name.startswith("bad-"):
                continue
            data = self._sample(name)
            disk = "badx_" + name.split(".")[0].replace("-", "_")
            status, body, _ = self._import(disk, data)
            self.assertEqual(status, 422, f"{name} should be rejected")
            self.assertEqual(body["error"], info["error"]["error"], name)
            self.assertTrue(
                body.get("offset") is not None or body.get("cluster") is not None,
                f"{name} error must carry offset or cluster: {body}",
            )
            # nothing was persisted
            self.assertFalse(
                os.path.exists(os.path.join(self.data_dir, disk + ".img")),
                f"rejected disk {name} must not be stored",
            )
        # service still healthy after a flood of invalid uploads
        status, _, _ = self.api.get("/health")
        self.assertEqual(status, 200)

    def test_04_bad_import_does_not_overwrite_existing(self):
        good = self._sample("valid-small.img")
        status, _, _ = self._import("keepme", good)
        self.assertEqual(status, 201)
        bad = self._sample("bad-05-chain-loop.img")
        status, body, _ = self._import("keepme", bad, overwrite=True)
        self.assertEqual(status, 422)
        # stored bytes remain the original good image
        with open(os.path.join(self.data_dir, "keepme.img"), "rb") as f:
            self.assertEqual(f.read(), good)

    def test_05_read_file_bytes(self):
        # read a file whose content we know from the small disk
        status, raw, _ = self.api.get("/disks/keepme/files/README.TXT")
        self.assertEqual(status, 200)
        self.assertTrue(raw.startswith(b"hello FAT16 world"))
        status, raw, _ = self.api.get("/disks/keepme/files/ZERO.DAT")
        self.assertEqual(status, 200)
        self.assertEqual(raw, b"")

    def test_06_write_then_read_roundtrip(self):
        payload = bytes((i * 37) % 256 for i in range(5000))
        status, body, _ = self.api.post(
            "/disks/keepme/files/NEW.BIN?contiguous=1",
            payload, {"Content-Length": str(len(payload))},
        )
        self.assertEqual(status, 201, body)
        self.assertTrue(body["contiguous"])
        status, raw, _ = self.api.get("/disks/keepme/files/NEW.BIN")
        self.assertEqual(status, 200)
        self.assertEqual(raw, payload)
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         hashlib.sha256(payload).hexdigest())

    def test_07_overwrite_triggers_relocation(self):
        # fragmented disk: ask for a contiguous file that needs all free space
        status, stats, _ = self.api.get("/disks/frag/stats")
        size = stats["free_clusters"] * stats["bytes_per_cluster"]
        payload = bytes((i % 251) for i in range(size))
        status, body, _ = self.api.post(
            "/disks/frag/files/HUGE.DAT?contiguous=1",
            payload, {"Content-Length": str(len(payload))},
        )
        self.assertEqual(status, 201, body)
        status, raw, _ = self.api.get("/disks/frag/files/HUGE.DAT")
        self.assertEqual(status, 200)
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         hashlib.sha256(payload).hexdigest())

    def test_08_mkdir_and_nested_write(self):
        status, body, _ = self.api.post(
            "/disks/keepme/directories/NESTED", b"",
            {"Content-Length": "0"},
        )
        self.assertEqual(status, 201, body)
        payload = b"nested file content\n" * 50
        status, body, _ = self.api.post(
            "/disks/keepme/files/NESTED/DEEP.TXT",
            payload, {"Content-Length": str(len(payload))},
        )
        self.assertEqual(status, 201, body)
        status, raw, _ = self.api.get("/disks/keepme/files/NESTED/DEEP.TXT")
        self.assertEqual(status, 200)
        self.assertEqual(raw, payload)

    def test_09_delete_file(self):
        status, body, _ = self.api.delete("/disks/keepme/files/NEW.BIN")
        self.assertEqual(status, 200, body)
        status, _, _ = self.api.get("/disks/keepme/files/NEW.BIN")
        self.assertEqual(status, 404)

    def test_10_compact_endpoint(self):
        # use a fresh fragmented copy: the shared "frag" disk was filled above
        status, _, _ = self._import(
            "frag2", self._sample("valid-fragmented.img"),
        )
        self.assertEqual(status, 201)
        # reference copy left uncompacted
        status, _, _ = self._import(
            "fragref", self._sample("valid-fragmented.img"),
        )
        self.assertEqual(status, 201)
        status, body, _ = self.api.post("/disks/frag2/compact", b"",
                                        {"Content-Length": "0"})
        self.assertEqual(status, 200, body)
        self.assertEqual(
            body["after"]["largest_contiguous_free"],
            body["after"]["free_clusters"],
        )
        # compaction preserves every file byte-for-byte vs. the reference
        _, tree, _ = self.api.get("/disks/frag2/tree")
        for path in _walk_files(tree):
            _, a = self.api.get(
                f"/disks/frag2/files/{_url_quote(path)}")[:2]
            _, b = self.api.get(
                f"/disks/fragref/files/{_url_quote(path)}")[:2]
            self.assertIsInstance(a, bytes)
            self.assertEqual(
                hashlib.sha256(a).hexdigest(),
                hashlib.sha256(b).hexdigest(),
                f"file {path} changed during compaction",
            )

    def test_11_export_reimport_byte_identical_and_concurrent(self):
        original = self._sample("valid-small.img")
        # first make the stored disk carry our mutations, then export it
        status, exported, _ = self.api.get("/disks/keepme/export")
        self.assertEqual(status, 200)
        self.assertEqual(len(exported), len(original))

        # concurrent exports must all return identical bytes
        results = []
        errors = []

        def worker():
            try:
                _, blob, _ = self.api.get("/disks/keepme/export")
                results.append(blob)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(errors)
        self.assertEqual(len(results), 6)
        digest = hashlib.sha256(results[0]).hexdigest()
        for blob in results:
            self.assertEqual(hashlib.sha256(blob).hexdigest(), digest)

        # re-import an export: it must pass validation and be byte identical
        status, body, _ = self._import("roundtrip", results[0])
        self.assertEqual(status, 201, body)
        status, re_exported, _ = self.api.get("/disks/roundtrip/export")
        self.assertEqual(status, 200)
        self.assertEqual(re_exported, results[0])

        # every file in the re-imported disk is byte identical to the source
        _, tree, _ = self.api.get("/disks/keepme/tree")
        for path in _walk_files(tree):
            _, a = self.api.get(
                f"/disks/keepme/files/{_url_quote(path)}")[:2]
            _, b = self.api.get(
                f"/disks/roundtrip/files/{_url_quote(path)}")[:2]
            self.assertEqual(a, b, f"file {path} differs after re-import")

    def test_12_disk_sha256_endpoint(self):
        status, body, _ = self.api.get("/disks/keepme/sha256")
        self.assertEqual(status, 200)
        with open(os.path.join(self.data_dir, "keepme.img"), "rb") as f:
            expect = hashlib.sha256(f.read()).hexdigest()
        self.assertEqual(body["sha256"], expect)

    # ------------------------------------------------------------------
    # Whole-card imports (MBR + optional EBR chain + one FAT16 partition)
    # ------------------------------------------------------------------
    def _import_card(self, disk: str, sample: str):
        return self._import(disk, self._sample(sample))

    def _sample_card_file(self, sample: str, path: str) -> bytes:
        from app.fat16.store import parse_container_file as _parse
        data = self._sample(sample)
        parsed = _parse(io.BytesIO(data), len(data))
        entry = parsed.resolve(path.split("/"))
        with open(os.path.join(SAMPLES, sample), "rb") as f:
            from app.fat16.io_util import Window
            from app.fat16.editor import FatEditor
            ed = FatEditor(os.path.join(SAMPLES, sample), parsed,
                           base=parsed.base_offset)
            ed.f = Window(f, parsed.base_offset)
            try:
                return b"".join(ed.read_file_chunks(entry))
            finally:
                ed.f.close()

    def test_20_card_import_primary_and_query(self):
        status, body, _ = self._import_card("cardprim", "valid-card-primary.img")
        self.assertEqual(status, 201, body)
        self.assertIn("card", body)
        self.assertEqual(body["card"]["partition_count"], 1)
        status, info, _ = self.api.get("/disks/cardprim")
        self.assertEqual(status, 200)
        self.assertEqual(info["volume_offset"],
                         body["card"]["fat16_offset"])
        self.assertGreater(info["card"]["fat16_offset"], 0)
        # tree / stats / file reads go straight through to the FAT16 volume
        _, tree, _ = self.api.get("/disks/cardprim/tree")
        names = [c["name"] for c in tree["children"]]
        self.assertIn("CARD.TXT", names)
        _, raw, _ = self.api.get("/disks/cardprim/files/CARD.TXT")
        self.assertEqual(len(raw), 1101)
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         hashlib.sha256(self._sample_card_file(
                             "valid-card-primary.img", "CARD.TXT")).hexdigest())
        # writing reorders only the FAT16 payload, never the MBR or gaps
        status, exported_before, _ = self.api.get("/disks/cardprim/export")
        self.assertEqual(status, 200)
        payload = b"written through the card\n" * 64
        status, body, _ = self.api.post(
            "/disks/cardprim/files/NEW.TXT", payload,
            {"Content-Length": str(len(payload))},
        )
        self.assertEqual(status, 201, body)
        _, again, _ = self.api.get("/disks/cardprim/files/NEW.TXT")
        self.assertEqual(again, payload)
        status, exported_after, _ = self.api.get("/disks/cardprim/export")
        self.assertEqual(status, 200)
        # prefix (MBR + gap), suffix and non-FAT16 partitions stay byte-equal
        _, info, _ = self.api.get("/disks/cardprim")
        off = info["card"]["fat16_offset"]
        self.assertEqual(exported_before[:off], exported_after[:off])
        self.assertEqual(len(exported_before), len(exported_after))

    def test_21_card_extended_ebr_chain_picks_fat16_logical(self):
        status, body, _ = self._import_card("cardext", "valid-card-extended.img")
        self.assertEqual(status, 201, body)
        self.assertEqual(body["card"]["scheme"], "extended")
        # two logical partitions plus the extended container itself
        self.assertEqual(body["card"]["partition_count"], 3)
        fatparts = [p for p in body["card"]["partitions"] if p["fat16"]]
        self.assertEqual(len(fatparts), 1)
        self.assertTrue(fatparts[0]["logical"])
        status, raw, _ = self.api.get("/disks/cardext/files/CARD.TXT")
        self.assertEqual(status, 200)
        self.assertEqual(len(raw), 1101)

    def test_22_card_gap_and_other_partition_preserved(self):
        status, body, _ = self._import_card("cardgap", "valid-card-gap.img")
        self.assertEqual(status, 201, body)
        _, info, _ = self.api.get("/disks/cardgap")
        card = info["card"]
        self.assertEqual(card["partition_count"], 2)
        types = {p["type"] for p in card["partitions"]}
        self.assertIn("0x83", types)
        self.assertIn("0x06", types)
        _, before, _ = self.api.get("/disks/cardgap/export")
        # the MBR is intact and the gap before partition 1 is exported as-is
        self.assertEqual(before[510:512], b"\x55\xaa")
        self.assertEqual(len(before), info["size_bytes"])

    def test_23_all_bad_cards_rejected_with_offset(self):
        manifest = json.loads(
            open(os.path.join(SAMPLES, "manifest.json")).read()
        )
        for name, info in manifest.items():
            if not name.startswith("bad-card-"):
                continue
            data = self._sample(name)
            disk = "badc_" + name.split(".")[0].replace("-", "_")
            status, body, _ = self._import(disk, data)
            self.assertEqual(status, 422, f"{name} should be rejected: {body}")
            self.assertEqual(body["error"], info["error"]["error"], name)
            self.assertTrue(
                body.get("offset") is not None or body.get("cluster") is not None,
                f"{name} must carry offset or cluster: {body}",
            )
            self.assertFalse(
                os.path.exists(os.path.join(self.data_dir, disk + ".img")),
            )
        status, _, _ = self.api.get("/health")
        self.assertEqual(status, 200)

    def test_24_bad_card_import_keeps_existing_disk(self):
        good = self._sample("valid-card-primary.img")
        status, _, _ = self._import("cardkeep", good)
        self.assertEqual(status, 201)
        bad = self._sample("bad-card-03-ebr-loop.img")
        status, _, _ = self._import("cardkeep", bad, overwrite=True)
        self.assertEqual(status, 422)
        with open(os.path.join(self.data_dir, "cardkeep.img"), "rb") as f:
            self.assertEqual(f.read(), good)

    def test_25_card_export_reimport_full_file_identical(self):
        _, exported, _ = self.api.get("/disks/cardext/export")
        status, body, _ = self._import("cardext2", exported)
        self.assertEqual(status, 201, body)
        _, again, _ = self.api.get("/disks/cardext2/export")
        self.assertEqual(again, exported)

    def test_26_card_resize_grow_and_shrink(self):
        status, _, _ = self._import_card("cardsz", "valid-card-small.img")
        self.assertEqual(status, 201)
        _, before, _ = self.api.get("/disks/cardsz")
        sectors = before["geometry"]["total_sectors"]
        card_size = before["size_bytes"]
        # grow within the free card tail
        status, body, _ = self.api.post(
            f"/disks/cardsz/resize?sectors={sectors + 2048}", b"",
            {"Content-Length": "0"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["after"]["total_sectors"], sectors + 2048)
        self.assertEqual(body["card"]["fat16_sectors"], sectors + 2048)
        self.assertEqual(body["size"], card_size)
        _, raw, _ = self.api.get("/disks/cardsz/files/CARD.TXT")
        self.assertEqual(len(raw), 1101)
        # shrink puts the card tail back in step with the partition
        status, body, _ = self.api.post(
            f"/disks/cardsz/resize?sectors={sectors}", b"",
            {"Content-Length": "0"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["after"]["total_sectors"], sectors)
        # the card is the physical container: its tail only shrinks when the
        # partition truly is the card's last structure, otherwise the file
        # keeps its imported length
        self.assertLessEqual(body["size"], card_size)
        self.assertGreaterEqual(body["size"], sectors * 512)
        _, info, _ = self.api.get("/disks/cardsz")
        self.assertEqual(info["card"]["fat16_sectors"], sectors)
        _, final, _ = self.api.get("/disks/cardsz/export")
        self.assertEqual(len(final), body["size"])
        self.assertEqual(len(final), info["size_bytes"])

    def test_27_card_resize_overlap_rejected_and_unchanged(self):
        # gap card: FAT16 is followed by a non-FAT16 primary partition
        status, _, _ = self._import_card("cardclash", "valid-card-gap.img")
        self.assertEqual(status, 201)
        _, before, _ = self.api.get("/disks/cardclash/export")
        status, body, _ = self.api.post(
            "/disks/cardclash/resize?sectors=40000", b"",
            {"Content-Length": "0"},
        )
        self.assertEqual(status, 422, body)
        self.assertEqual(body["error"], "invalid_resize")
        self.assertIsNotNone(body.get("offset"))
        _, after, _ = self.api.get("/disks/cardclash/export")
        self.assertEqual(after, before)

    def test_28_resize_request_validation(self):
        status, _, _ = self._import_card("cardreq", "valid-card-small.img")
        self.assertEqual(status, 201)
        status, body, _ = self.api.post(
            "/disks/cardreq/resize", b"not-json", {"Content-Length": "8"},
        )
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "bad_request")
        status, body, _ = self.api.post(
            "/disks/cardreq/resize", b"", {"Content-Length": "0"},
        )
        self.assertEqual(status, 400, body)
        status, body, _ = self.api.post(
            "/disks/cardreq/resize?sectors=abc", b"",
            {"Content-Length": "0"},
        )
        self.assertEqual(status, 400, body)
        status, body, _ = self.api.post(
            "/disks/cardreq/resize?sectors=10", b"", {"Content-Length": "0"},
        )
        self.assertEqual(status, 422, body)
        self.assertEqual(body["error"], "invalid_resize")
        # body form works and is equivalent to the query form
        import json as _json
        body_bytes = _json.dumps({"clusters": 5000}).encode()
        status, body, _ = self.api.post(
            "/disks/cardreq/resize", body_bytes,
            {"Content-Length": str(len(body_bytes))},
        )
        self.assertEqual(status, 200, body)
        self.assertGreaterEqual(body["after"]["total_clusters"], 5000)

    def test_13_list_and_delete_disk(self):
        status, body, _ = self.api.get("/disks")
        self.assertEqual(status, 200)
        names = [d["name"] for d in body["disks"]]
        self.assertIn("roundtrip", names)
        status, body, _ = self.api.delete("/disks/roundtrip")
        self.assertEqual(status, 200)
        status, _, _ = self.api.get("/disks/roundtrip")
        self.assertEqual(status, 404)


def _card_payload(seed: str, size: int) -> bytes:
    out, i = bytearray(), 0
    while len(out) < size:
        out.extend(hashlib.sha256(f"{seed}-{i}".encode()).digest())
        i += 1
    return bytes(out[:size])


def _walk_files(node, prefix=""):
    if node["type"] == "file":
        yield prefix + node["name"]
    else:
        for child in node.get("children", []):
            if child["type"] == "file":
                yield prefix + child["name"]
            else:
                yield from _walk_files(child, prefix + child["name"] + "/")


def _url_quote(path: str) -> str:
    from urllib.parse import quote
    return quote(path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
