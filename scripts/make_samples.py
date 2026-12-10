"""Generate the shipped valid (fragmented) and corrupted FAT16 sample images.

Run with:  python -m scripts.make_samples [output_dir]

The samples are deterministic so SHA-256 based tests can pin them.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import sys

# Allow `python3 -I scripts/make_samples.py` from any working directory.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.fat16 import geometry as G
from app.fat16.builder import ImageBuilder
from app.fat16.errors import FatError
from app.fat16.geometry import (
    BOOT_SIGNATURE_OFF,
    BPB_BYTES_PER_SEC,
    BPB_NUM_FATS,
    DIR_ATTR,
    DIR_FILE_SIZE,
    DIR_FST_CLUS_LO,
    DIR_NAME,
    DIR_ENTRY_SIZE,
    FAT_BAD,
    FAT_EOC,
    FAT_FREE,
    FIRST_DATA_CLUSTER,
)
from app.fat16.parser import parse_image

# 8 MiB image: 512-byte sectors, 2 sectors/cluster -> 1 KiB clusters, 6539
# data clusters which is a genuine FAT16 volume (> 4085, <= 65524).
TOTAL_SECTORS = 16384
BPS = 512
SPC = 2


def _payload(seed: str, size: int) -> bytes:
    """Deterministic non-trivial payload."""
    out = bytearray()
    counter = 0
    while len(out) < size:
        out.extend(hashlib.sha256(f"{seed}-{counter}".encode()).digest())
        counter += 1
    return bytes(out[:size])


def build_fragmented_valid() -> bytes:
    """A legal but heavily fragmented disk.

    Layout strategy: interleave large filler files with the real files across
    the whole data region, then delete every filler. The surviving real files
    (plus a deliberately fragmented one) split the free space into many large
    but non-contiguous holes, so the largest contiguous free run is far smaller
    than the total free cluster count.
    """
    b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
    # eight large fillers (~850 clusters each) separate the surviving entries.
    # The very last thing allocated is a real file, so deleting the fillers
    # cannot leave one giant free run at the end of the data region.
    hole = 850

    def filler(n: int) -> None:
        b.add_file(
            f"FILLER{n} TXT".encode(), _payload(f"filler{n}", b.bpc * hole),
        )

    filler(1)
    b.add_file(b"REAL1   TXT", _payload("real1", b.bpc * 6 + 137))
    filler(2)
    b.add_file(b"REAL2   BIN", _payload("real2", b.bpc * 5 + 901))
    filler(3)
    b.add_file(b"REAL3   DAT", _payload("real3", b.bpc * 3 + 17))
    filler(4)

    sub = b.add_directory(b"SUBDIR     ")
    b.add_file(b"INSIDE  TXT", _payload("inside", b.bpc * 4 + 55),
               parent_head=sub)
    b.add_file(b"EMPTY   TXT", b"", parent_head=sub)
    filler(5)
    b.add_file(b"REAL4   LOG", _payload("real4", b.bpc * 7 + 3))
    filler(6)
    b.add_file(b"REAL5   CFG", _payload("real5", b.bpc * 2 + 77))
    filler(7)
    b.add_file(b"REAL6   KEY", _payload("real6", b.bpc * 3 + 251))
    filler(8)

    # deliberately fragmented extra file: individual free clusters spread
    # across separate holes left by the filler files. Allocate it LAST so it
    # also caps the tail of the data region.
    frag_chain = b.allocate_spaced(8)
    frag_head = frag_chain[0]
    frag_size = b.bpc * 7 + 333  # -> exactly 8 clusters
    b._write_chain_data(frag_chain, _payload("frag", frag_size))
    b.root_listing.append({
        "name": b"FRAGMENTDAT", "attr": 0x20, "head": frag_head,
        "size": frag_size,
    })

    # delete fillers -> many interleaved free holes fragment the free space
    for i in range(1, 9):
        name = f"FILLER{i} TXT".encode()
        item = b.remove_listing(name)
        b.free_chain(item["head"])

    image = b.build()
    # prove it is valid and genuinely fragmented
    from io import BytesIO
    parsed = parse_image(BytesIO(image), len(image))
    runs = _free_runs(parsed)
    assert len(runs) >= 6, f"expected fragmented free space, got runs {runs}"
    stats = parsed.stats()
    assert stats["largest_contiguous_free"] * 2 <= stats["free_clusters"], (
        "largest contiguous free run should be at most half of all free "
        f"clusters: {stats}"
    )
    # the fragmented file really spans non-adjacent clusters
    frag_entry = parsed.resolve(["FRAGMENT.DAT"])
    frag_chain_check = parsed.chain_of(frag_entry.first_cluster)
    gaps = sum(
        1 for a, c in zip(frag_chain_check, frag_chain_check[1:])
        if c != a + 1
    )
    assert gaps >= 1, "FRAGMENT.DAT must contain a non-contiguous jump"
    return image


def _chain_of(fat, head, max_cluster):
    out = []
    cur = head
    seen = set()
    while FIRST_DATA_CLUSTER <= cur <= max_cluster and cur not in seen:
        seen.add(cur)
        out.append(cur)
        nxt = fat[cur]
        if nxt >= FAT_EOC:
            break
        cur = nxt
    return out


def _free_runs(parsed):
    runs, run = [], 0
    for c in range(FIRST_DATA_CLUSTER, parsed.geo.max_cluster + 1):
        if parsed.fat[c] == FAT_FREE:
            run += 1
        else:
            if run:
                runs.append(run)
            run = 0
    if run:
        runs.append(run)
    return runs


def build_small_valid() -> bytes:
    """A compact, mostly clean disk for round-trip and CRUD tests."""
    b = ImageBuilder(TOTAL_SECTORS, BPS, SPC, volume_label="SMALLDISK")
    b.add_file(b"README  TXT", b"hello FAT16 world\n" * 100)
    d = b.add_directory(b"DOCS       ")
    b.add_file(b"SPEC    TXT", _payload("spec", b.bpc * 2 + 11),
               parent_head=d)
    b.add_file(b"ZERO    DAT", b"")
    image = b.build()
    from io import BytesIO
    parse_image(BytesIO(image), len(image))
    return image


# ---------------------------------------------------------------------------
# Corruption samples
# ---------------------------------------------------------------------------
def _base_valid() -> tuple[ImageBuilder, bytes]:
    b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
    b.add_file(b"ALPHA   TXT", _payload("alpha", b.bpc * 2 + 50))
    d = b.add_directory(b"DIR1       ")
    b.add_file(b"BETA    BIN", _payload("beta", b.bpc + 7), parent_head=d)
    return b, b.build()


def sample_bad_signature() -> bytes:
    b, image = _base_valid()
    image = bytearray(image)
    struct.pack_into("<H", image, BOOT_SIGNATURE_OFF, 0x0000)
    return bytes(image)


def sample_bad_bpb() -> bytes:
    b, image = _base_valid()
    image = bytearray(image)
    struct.pack_into("<H", image, BPB_BYTES_PER_SEC, 1000)  # not a power of two
    return bytes(image)


def sample_truncated() -> bytes:
    b, image = _base_valid()
    return image[: len(image) - 513]


def sample_fat_mismatch() -> bytes:
    b, image = _base_valid()
    image = bytearray(image)
    geo = G.Geometry(bytes(image[:512]))
    # flip one byte in the second FAT only
    off = geo.fat_start_byte + geo.fat_byte_size + 10
    image[off] ^= 0xFF
    return bytes(image)


def sample_chain_loop() -> bytes:
    b, _ = _base_valid()
    head = b.root_listing[0]["head"]
    chain = _chain_of(b.fat, head, b.max_cluster)
    # make the last cluster point back at the first -> loop
    b.set_fat(chain[-1], head)
    return b.build()


def sample_directory_cycle() -> bytes:
    b, _ = _base_valid()
    dir_head = next(iter(b.dir_listings))
    image = bytearray(b.build())
    root_off = (b.reserved + b.num_fats * b.fat_sectors) * b.bps
    # slot 0 = volume label, slot 1 = ALPHA.TXT, slot 2 = DIR1
    dup_slot = root_off + 3 * DIR_ENTRY_SIZE
    src_slot = root_off + 2 * DIR_ENTRY_SIZE
    # duplicate the DIR1 entry under a second name: the same directory cluster
    # becomes reachable from two parents, which is a directory graph cycle
    image[dup_slot:dup_slot + DIR_ENTRY_SIZE] = image[
        src_slot:src_slot + DIR_ENTRY_SIZE
    ]
    image[dup_slot + DIR_NAME:dup_slot + DIR_NAME + 11] = b"DIR2       "
    return bytes(image)


def sample_bad_cluster_ref() -> bytes:
    b, _ = _base_valid()
    head = b.root_listing[0]["head"]
    chain = _chain_of(b.fat, head, b.max_cluster)
    # chain points beyond the data region
    b.set_fat(chain[-1], b.max_cluster + 50)
    return b.build()


def sample_cross_linked() -> bytes:
    b, _ = _base_valid()
    head_a = b.root_listing[0]["head"]
    d_head = next(iter(b.dir_listings))
    image = bytearray(b.build())
    # repoint B's directory entry at an interior cluster of A's chain while
    # leaving B's original chain allocated. The FAT stays structurally valid;
    # the ownership scan rejects it because one cluster has two owners and
    # B's old clusters become unreferenced.
    chain_a = _chain_of(b.fat, head_a, b.max_cluster)
    shared = chain_a[1]
    entry_off = _entry_offset(b, d_head, 0)
    struct.pack_into("<H", image, entry_off + DIR_FST_CLUS_LO, shared)
    struct.pack_into("<I", image, entry_off + DIR_FILE_SIZE, b.bpc)
    return bytes(image)


def _entry_offset(builder: ImageBuilder, dir_head: int, index: int) -> int:
    # offset of the index-th non-dot entry inside a one-cluster subdirectory
    return (
        builder.cluster_offset(dir_head)
        + (2 + index) * DIR_ENTRY_SIZE
    )


def sample_orphan() -> bytes:
    b, _ = _base_valid()
    # allocate a cluster and give it an EOC marker but no directory entry
    free_cluster = next(
        c for c in range(FIRST_DATA_CLUSTER, b.max_cluster + 1)
        if b.fat[c] == FAT_FREE
    )
    b.set_fat(free_cluster, FAT_EOC)
    return b.build()


def sample_dotdot_wrong() -> bytes:
    b, _ = _base_valid()
    dir_head = next(iter(b.dir_listings))
    image = bytearray(b.build())
    # ".." entry (second slot) first cluster -> cluster 99 instead of 0 (root)
    off = b.cluster_offset(dir_head) + DIR_ENTRY_SIZE + DIR_FST_CLUS_LO
    struct.pack_into("<H", image, off, 99)
    return bytes(image)


def sample_length_mismatch() -> bytes:
    b, _ = _base_valid()
    entry = b.root_listing[0]
    image = bytearray(b.build())
    # claim a much larger size than the chain can hold
    off = _root_entry_offset(b, 0) + DIR_FILE_SIZE
    struct.pack_into("<I", image, off, entry["size"] + b.bpc * 10)
    return bytes(image)


def _root_entry_offset(builder: ImageBuilder, index: int) -> int:
    root_off = (
        builder.reserved + builder.num_fats * builder.fat_sectors
    ) * builder.bps
    # slot 0 is the volume label
    return root_off + (1 + index) * DIR_ENTRY_SIZE


def sample_bad_marker() -> bytes:
    b, _ = _base_valid()
    # mark a free cluster as bad, then reference it from a file chain
    head = b.root_listing[0]["head"]
    chain = _chain_of(b.fat, head, b.max_cluster)
    target = chain[0]
    b.set_fat(target, FAT_BAD)
    return b.build()


def sample_fat12_sized() -> bytes:
    # A volume whose geometry yields fewer than 4085 data clusters is FAT12,
    # not FAT16, even though its type label claims FAT16.
    b = ImageBuilder(total_sectors=2048, bytes_per_sector=512,
                     sectors_per_cluster=1)
    b.add_file(b"SMALL   TXT", _payload("small", 200))
    return b.build()


SAMPLES = {
    "valid-fragmented.img": build_fragmented_valid,
    "valid-small.img": build_small_valid,
    "bad-01-signature.img": sample_bad_signature,
    "bad-02-bpb.img": sample_bad_bpb,
    "bad-03-truncated.img": sample_truncated,
    "bad-04-fat-mismatch.img": sample_fat_mismatch,
    "bad-05-chain-loop.img": sample_chain_loop,
    "bad-06-directory-cycle.img": sample_directory_cycle,
    "bad-07-bad-cluster.img": sample_bad_cluster_ref,
    "bad-08-cross-linked.img": sample_cross_linked,
    "bad-09-orphan.img": sample_orphan,
    "bad-10-dotdot-wrong.img": sample_dotdot_wrong,
    "bad-11-length-mismatch.img": sample_length_mismatch,
    "bad-12-bad-marker-referenced.img": sample_bad_marker,
    "bad-13-fat12-sized.img": sample_fat12_sized,
}

# Every bad sample must fail validation with this expected error code.
EXPECTED_BAD_CODES = {
    "bad-01-signature.img": "invalid_signature",
    "bad-02-bpb.img": "invalid_bpb",
    "bad-03-truncated.img": "truncated_image",
    "bad-04-fat-mismatch.img": "fat_mismatch",
    "bad-05-chain-loop.img": "bad_cluster_chain",
    "bad-06-directory-cycle.img": "directory_cycle",
    "bad-07-bad-cluster.img": "bad_cluster_reference",
    "bad-08-cross-linked.img": "cross_linked_cluster",
    "bad-09-orphan.img": "orphan_cluster",
    "bad-10-dotdot-wrong.img": "bad_directory_entry",
    "bad-11-length-mismatch.img": "length_cluster_mismatch",
    "bad-12-bad-marker-referenced.img": "bad_cluster_reference",
    "bad-13-fat12-sized.img": "bad_cluster_chain",
}


def generate(out_dir: str) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    manifest = {}
    from io import BytesIO
    for name, factory in SAMPLES.items():
        data = factory()
        path = os.path.join(out_dir, name)
        with open(path, "wb") as f:
            f.write(data)
        info = {
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "valid": not name.startswith("bad-"),
        }
        try:
            parsed = parse_image(BytesIO(data), len(data))
            info["validation"] = "accepted"
            info["stats"] = parsed.stats()
        except FatError as exc:
            info["validation"] = "rejected"
            info["error"] = exc.to_dict()
            if name in EXPECTED_BAD_CODES:
                assert exc.code == EXPECTED_BAD_CODES[name], (
                    name, exc.code, EXPECTED_BAD_CODES[name],
                )
        manifest[name] = info
    with open(os.path.join(out_dir, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=2, sort_keys=True)
    return manifest


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "samples"
    manifest = generate(out)
    for name, info in sorted(manifest.items()):
        print(f"{name:35s} {info['validation']:9s} "
              f"{info['size']:8d}  {info['sha256'][:16]}...")
