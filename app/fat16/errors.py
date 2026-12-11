"""Structured FAT16 validation errors.

Every error carries an ``offset`` and/or ``cluster`` so the API can report the
exact byte offset (into the image / FAT / directory) or cluster number where a
disk image is invalid.
"""

from __future__ import annotations


class FatError(Exception):
    """Base class for every FAT16 error.

    Attributes
    ----------
    code:       stable machine readable error code
    offset:     absolute byte offset into the image, when known
    cluster:    cluster number (data region logical numbering, >= 2), when known
    detail:     human readable explanation
    """

    code = "fat_error"

    def __init__(self, detail: str, offset: int | None = None,
                 cluster: int | None = None, code: str | None = None):
        super().__init__(detail)
        self.detail = detail
        self.offset = offset
        self.cluster = cluster
        if code is not None:
            self.code = code

    def to_dict(self) -> dict:
        out = {"error": self.code, "detail": self.detail}
        if self.offset is not None:
            out["offset"] = self.offset
        if self.cluster is not None:
            out["cluster"] = self.cluster
        return out


class SignatureError(FatError):
    code = "invalid_signature"


class BpbError(FatError):
    code = "invalid_bpb"


class TruncatedImageError(FatError):
    code = "truncated_image"


class FatMismatchError(FatError):
    code = "fat_mismatch"


class ChainError(FatError):
    code = "bad_cluster_chain"


class DirectoryCycleError(FatError):
    code = "directory_cycle"


class BadClusterError(FatError):
    code = "bad_cluster_reference"


class CrossLinkError(FatError):
    code = "cross_linked_cluster"


class OrphanClusterError(FatError):
    code = "orphan_cluster"


class DirectoryError(FatError):
    code = "bad_directory_entry"


class LengthMismatchError(FatError):
    code = "length_cluster_mismatch"


class NameError(FatError):
    code = "invalid_name"


class AllocationError(FatError):
    code = "allocation_failed"


class NotFoundError(FatError):
    code = "not_found"


class ConflictError(FatError):
    code = "conflict"


class PartitionError(FatError):
    """Malformed MBR/EBR partition table (entry fields, overlap, extras)."""
    code = "invalid_partition_table"


class PartitionOverlapError(PartitionError):
    code = "partition_overlap"


class EbrChainError(PartitionError):
    code = "invalid_ebr_chain"


class NoFat16PartitionError(PartitionError):
    code = "no_fat16_partition"


class MultipleFat16PartitionsError(PartitionError):
    code = "multiple_fat16_partitions"


class NestedDiskError(PartitionError):
    code = "nested_disk"


class ResizeError(FatError):
    """A resize request would leave the FAT16 volume in an illegal state."""
    code = "invalid_resize"
