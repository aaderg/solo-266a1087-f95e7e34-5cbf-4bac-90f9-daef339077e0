"""FAT16 constants, BPB geometry helpers and pure 8.3 naming rules."""

from __future__ import annotations

import struct

from .errors import BpbError, NameError, TruncatedImageError

# ---------------------------------------------------------------------------
# Boot sector / BPB layout
# ---------------------------------------------------------------------------
BS_JMP_BOOT = 0            # 3 bytes  jmp instruction
BS_OEM_NAME = 3            # 8 bytes
BPB_BYTES_PER_SEC = 11     # WORD
BPB_SEC_PER_CLUS = 13      # BYTE
BPB_RSVD_SEC_CNT = 14      # WORD
BPB_NUM_FATS = 16          # BYTE
BPB_ROOT_ENT_CNT = 17      # WORD
BPB_TOT_SEC_16 = 19        # WORD
BPB_MEDIA = 21             # BYTE
BPB_FATSZ_16 = 22          # WORD
BPB_SEC_PER_TRK = 24       # WORD
BPB_NUM_HEADS = 26         # WORD
BPB_HIDD_SEC = 28          # DWORD
BPB_TOT_SEC_32 = 32        # DWORD
# FAT16 extended BPB
BS_DRV_NUM = 36            # BYTE
BS_RESERVED1 = 37          # BYTE
BS_BOOT_SIG = 38           # BYTE  must be 0x29
BS_VOL_ID = 39             # DWORD
BS_VOL_LAB = 43            # 11 bytes
BS_FIL_SYS_TYPE = 54       # 8 bytes  "FAT16   "
BOOT_SIGNATURE_OFF = 510   # WORD  0xAA55
BOOT_SECTOR_SIZE = 512

# ---------------------------------------------------------------------------
# Directory entry layout (32 bytes, pure 8.3)
# ---------------------------------------------------------------------------
DIR_ENTRY_SIZE = 32
DIR_NAME = 0               # 11 bytes (8 name + 3 ext)
DIR_ATTR = 11              # BYTE
DIR_NT_RES = 12            # BYTE
DIR_CRT_TIME_TENTH = 13    # BYTE
DIR_CRT_TIME = 14          # WORD
DIR_CRT_DATE = 16          # WORD
DIR_LST_ACC_DATE = 18      # WORD
DIR_FST_CLUS_HI = 20       # WORD (must be 0 on FAT16)
DIR_WRT_TIME = 22          # WORD
DIR_WRT_DATE = 24          # WORD
DIR_FST_CLUS_LO = 26       # WORD
DIR_FILE_SIZE = 28         # DWORD

ATTR_READ_ONLY = 0x01
ATTR_HIDDEN = 0x02
ATTR_SYSTEM = 0x04
ATTR_VOLUME_ID = 0x08
ATTR_DIRECTORY = 0x10
ATTR_ARCHIVE = 0x20
ATTR_LONG_NAME = ATTR_READ_ONLY | ATTR_HIDDEN | ATTR_SYSTEM | ATTR_VOLUME_ID

DELETED_FLAG = 0xE5
LAST_ENTRY_ORD = 0x00
FREE_ENTRY_ORD = 0xE5

# ---------------------------------------------------------------------------
# FAT special values
# ---------------------------------------------------------------------------
FAT16_MIN_CLUSTERS = 4085
FAT16_MAX_CLUSTERS = 65524
FAT_FREE = 0x0000
FAT_RESERVED_MIN = 0xFFF0
FAT_BAD = 0xFFF7
FAT_EOC_MIN = 0xFFF8
FAT_EOC = 0xFFFF
FIRST_DATA_CLUSTER = 2

VALID_SECTOR_SIZES = (512, 1024, 2048, 4096)
VALID_SEC_PER_CLUS = (1, 2, 4, 8, 16, 32, 64, 128)


class Geometry:
    """Parsed and validated FAT16 geometry of an image."""

    def __init__(self, boot: bytes):
        if len(boot) < BOOT_SECTOR_SIZE:
            raise TruncatedImageError(
                "boot sector is shorter than 512 bytes",
                offset=len(boot),
            )
        self.boot = boot
        self.bytes_per_sector = struct.unpack_from("<H", boot, BPB_BYTES_PER_SEC)[0]
        self.sectors_per_cluster = boot[BPB_SEC_PER_CLUS]
        self.reserved_sectors = struct.unpack_from("<H", boot, BPB_RSVD_SEC_CNT)[0]
        self.num_fats = boot[BPB_NUM_FATS]
        self.root_entries = struct.unpack_from("<H", boot, BPB_ROOT_ENT_CNT)[0]
        self.total_sectors_16 = struct.unpack_from("<H", boot, BPB_TOT_SEC_16)[0]
        self.media = boot[BPB_MEDIA]
        self.fat_size_16 = struct.unpack_from("<H", boot, BPB_FATSZ_16)[0]
        self.hidden_sectors = struct.unpack_from("<I", boot, BPB_HIDD_SEC)[0]
        self.total_sectors_32 = struct.unpack_from("<I", boot, BPB_TOT_SEC_32)[0]
        self.boot_sig = boot[BS_BOOT_SIG]
        self.fs_type = boot[BS_FIL_SYS_TYPE:BS_FIL_SYS_TYPE + 8]
        self.vol_label = boot[BS_VOL_LAB:BS_VOL_LAB + 11]

        self._validate_bpb()

        self.total_sectors = (
            self.total_sectors_16 if self.total_sectors_16 != 0
            else self.total_sectors_32
        )
        self.fat_size_sectors = self.fat_size_16
        self.bytes_per_cluster = self.bytes_per_sector * self.sectors_per_cluster

        self.fat_start_sector = self.reserved_sectors
        self.fat_start_byte = self.fat_start_sector * self.bytes_per_sector
        self.fat_byte_size = self.fat_size_sectors * self.bytes_per_sector

        self.root_dir_sectors = (
            (self.root_entries * DIR_ENTRY_SIZE + self.bytes_per_sector - 1)
            // self.bytes_per_sector
        )
        self.root_dir_start_sector = (
            self.reserved_sectors + self.num_fats * self.fat_size_sectors
        )
        self.root_dir_start_byte = (
            self.root_dir_start_sector * self.bytes_per_sector
        )
        self.root_dir_byte_size = self.root_dir_sectors * self.bytes_per_sector

        self.data_start_sector = (
            self.root_dir_start_sector + self.root_dir_sectors
        )
        self.data_start_byte = self.data_start_sector * self.bytes_per_sector

        data_sectors = self.total_sectors - self.data_start_sector
        if self.sectors_per_cluster:
            self.total_clusters = data_sectors // self.sectors_per_cluster
        else:
            self.total_clusters = 0
        # Cluster ids run 2 .. count_clusters+1
        self.max_cluster = FIRST_DATA_CLUSTER + self.total_clusters - 1
        self.fat_entries = self.fat_byte_size // 2

        self.image_size = self.total_sectors * self.bytes_per_sector

    def _validate_bpb(self) -> None:
        b = self.boot
        if struct.unpack_from("<H", b, BOOT_SIGNATURE_OFF)[0] != 0xAA55:
            raise BpbError(
                "missing 0xAA55 boot sector signature",
                offset=BOOT_SIGNATURE_OFF,
                code="invalid_signature",
            )
        # jmp boot: either short jump EB xx 90 or near jump E9 xx xx
        if not (b[0] == 0xEB and b[2] == 0x90) and b[0] != 0xE9:
            raise BpbError(
                "invalid x86 jump instruction in boot sector", offset=BS_JMP_BOOT,
                code="invalid_signature",
            )
        if self.bytes_per_sector not in VALID_SECTOR_SIZES:
            raise BpbError(
                f"bytes-per-sector {self.bytes_per_sector} is not a power of two "
                f"in 512..4096",
                offset=BPB_BYTES_PER_SEC,
            )
        if self.sectors_per_cluster not in VALID_SEC_PER_CLUS:
            raise BpbError(
                f"sectors-per-cluster {self.sectors_per_cluster} is not a power "
                "of two in 1..128",
                offset=BPB_SEC_PER_CLUS,
            )
        if self.reserved_sectors == 0:
            raise BpbError(
                "reserved sector count must be >= 1", offset=BPB_RSVD_SEC_CNT,
            )
        if self.num_fats != 2:
            raise BpbError(
                f"only dual-FAT images are supported (numFats={self.num_fats})",
                offset=BPB_NUM_FATS,
            )
        if self.root_entries == 0 or (
            self.root_entries * DIR_ENTRY_SIZE
        ) % self.bytes_per_sector != 0:
            raise BpbError(
                "root entry count must be non zero and fill whole sectors",
                offset=BPB_ROOT_ENT_CNT,
            )
        if self.fat_size_16 == 0:
            raise BpbError(
                "FAT16 images require a non zero 16-bit FAT size",
                offset=BPB_FATSZ_16,
            )
        if self.total_sectors_16 == 0 and self.total_sectors_32 == 0:
            raise BpbError(
                "total sector count is zero in both 16/32 bit fields",
                offset=BPB_TOT_SEC_16,
            )
        if self.total_sectors_16 != 0 and self.total_sectors_32 != 0 and (
            self.total_sectors_16 != self.total_sectors_32
        ):
            raise BpbError(
                "16-bit and 32-bit total sector counts disagree",
                offset=BPB_TOT_SEC_32,
            )
        if self.media not in (0xF0, 0xF8, 0xF9, 0xFA, 0xFB, 0xFC, 0xFD, 0xFE, 0xFF):
            raise BpbError(
                f"invalid media descriptor 0x{self.media:02X}",
                offset=BPB_MEDIA,
            )
        if self.boot_sig != 0x29:
            raise BpbError(
                f"extended boot signature 0x{self.boot_sig:02X} != 0x29",
                offset=BS_BOOT_SIG,
            )
        if self.fs_type.rstrip(b" ") != b"FAT16":
            raise BpbError(
                f"file system type field {self.fs_type!r} is not 'FAT16'",
                offset=BS_FIL_SYS_TYPE,
            )

    def validate_fits(self, actual_size: int) -> None:
        """Make sure the whole described image exists on disk."""
        if actual_size < self.image_size:
            raise TruncatedImageError(
                f"image truncated: BPB describes {self.image_size} bytes but "
                f"only {actual_size} are present",
                offset=actual_size,
            )

    def cluster_offset(self, cluster: int) -> int:
        return self.data_start_byte + (
            cluster - FIRST_DATA_CLUSTER
        ) * self.bytes_per_cluster

    def fat_entry_offset(self, cluster: int, fat_index: int = 0) -> int:
        return (
            self.fat_start_byte
            + fat_index * self.fat_byte_size
            + cluster * 2
        )

    def cluster_in_range(self, cluster: int) -> bool:
        return FIRST_DATA_CLUSTER <= cluster <= self.max_cluster


# ---------------------------------------------------------------------------
# 8.3 naming
# ---------------------------------------------------------------------------
_ALLOWED_CHARS = set(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!#$%&'()-@^_`{}~ "
)
# space allowed only as field padding inside the on-disk 11 byte field; user
# supplied names may contain spaces as well (kept as-is then padded).
_RESERVED_NAMES = {".", ".."}


def _encode_part(part: str, length: int, field: str) -> bytes:
    # 8.3 names are case-insensitive: fold lower case to upper case first,
    # then validate against the legal on-disk character set.
    raw = part.encode("ascii").upper()
    if len(raw) > length:
        raise NameError(f"{field} part {part!r} exceeds {length} characters")
    for ch in raw:
        if chr(ch) not in _ALLOWED_CHARS:
            raise NameError(
                f"character {chr(ch)!r} is not legal in an 8.3 file name",
            )
    return raw.ljust(length, b" ")


def encode_name(name: str) -> bytes:
    """Encode a user supplied ``NAME.EXT`` string into the on-disk 11 bytes."""
    if name in _RESERVED_NAMES:
        raise NameError(f"{name!r} is reserved")
    if not name or name.strip() == "":
        raise NameError("empty file name")
    if "/" in name or "\\" in name or ":" in name:
        raise NameError(f"file name {name!r} contains a path separator")
    parts = name.split(".")
    if len(parts) > 2 or any(p == "" for p in parts) and name != ".":
        raise NameError(
            f"{name!r} is not a pure 8.3 name (single optional dot, no empty parts)"
        )
    base, ext = (parts + [""])[:2] if len(parts) == 2 else (parts[0], "")
    if not base:
        raise NameError(f"file name {name!r} has an empty base part")
    return _encode_part(base, 8, "name") + _encode_part(ext, 3, "extension")


def decode_name(field11: bytes) -> str:
    base = field11[:8].rstrip(b" ").decode("ascii", errors="replace")
    ext = field11[8:].rstrip(b" ").decode("ascii", errors="replace")
    return f"{base}.{ext}" if ext else base


def split_path(path: str) -> list[str]:
    """Split an API path into normalized 8.3 components (no wildcards)."""
    if path in ("", "/"):
        return []
    components = [c for c in path.replace("\\", "/").split("/") if c not in ("", ".")]
    if ".." in components:
        raise NameError("'..' components are not accepted in API paths")
    return components


# ---------------------------------------------------------------------------
# Whole-card (MBR / EBR) layout constants
# ---------------------------------------------------------------------------
MBR_SIGNATURE_OFF = 510
MBR_PART_TABLE_OFF = 446
MBR_PART_ENTRY_SIZE = 16
MBR_PART_ENTRY_COUNT = 4
PART_STATUS_BOOTABLE = 0x80
PART_STATUS_INACTIVE = 0x00
PART_TYPE_EXTENDED = (0x05, 0x0F, 0x85)
PART_TYPE_FAT16 = (0x04, 0x06, 0x0E)
PART_TYPE_EMPTY = 0x00
CARD_SECTOR_SIZE = 512


def fat_size_sectors(total_sectors: int, sec_per_clus: int, reserved: int,
                     num_fats: int, root_entries: int,
                     bytes_per_sec: int) -> int:
    """Smallest FAT size (whole sectors) that can describe the volume."""
    root_dir_sectors = (
        (root_entries * DIR_ENTRY_SIZE + bytes_per_sec - 1) // bytes_per_sec
    )
    numerator = total_sectors - reserved - root_dir_sectors
    denominator = num_fats + (bytes_per_sec // 2) * sec_per_clus
    return max(1, (numerator + denominator - 1) // denominator)


def layout_for_sectors(total_sectors: int, bytes_per_sector: int,
                       sectors_per_cluster: int, reserved: int,
                       num_fats: int, root_entries: int,
                       fat_sectors_override: int | None = None) -> dict:
    """Derive FAT16 geometry for a volume of ``total_sectors`` sectors.

    ``fat_sectors_override`` keeps an existing FAT region size when it is still
    large enough, so resizing never has to shift the data region needlessly.
    """
    fat_sectors = fat_size_sectors(
        total_sectors, sectors_per_cluster, reserved, num_fats, root_entries,
        bytes_per_sector,
    )
    if fat_sectors_override is not None:
        capacity = fat_sectors_override * bytes_per_sector // 2 - FIRST_DATA_CLUSTER
        data_sectors = (
            total_sectors - reserved - num_fats * fat_sectors_override
            - ((root_entries * DIR_ENTRY_SIZE + bytes_per_sector - 1)
               // bytes_per_sector)
        )
        if capacity > 0 and data_sectors // sectors_per_cluster <= capacity:
            fat_sectors = fat_sectors_override
    root_sectors = (
        (root_entries * DIR_ENTRY_SIZE + bytes_per_sector - 1)
        // bytes_per_sector
    )
    data_start = reserved + num_fats * fat_sectors + root_sectors
    data_sectors = total_sectors - data_start
    clusters = data_sectors // sectors_per_cluster if sectors_per_cluster else 0
    return {
        "total_sectors": total_sectors,
        "fat_size_sectors": fat_sectors,
        "root_dir_sectors": root_sectors,
        "data_start_sector": data_start,
        "total_clusters": clusters,
        "max_cluster": FIRST_DATA_CLUSTER + clusters - 1,
        "image_size": total_sectors * bytes_per_sector,
    }
