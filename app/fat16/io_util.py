"""Seekable byte-window adapter used for FAT16 volumes embedded in cards."""

from __future__ import annotations

from typing import BinaryIO


class Window:
    """Expose ``length`` bytes of ``raw`` starting at ``base`` as a file.

    Offsets handed to :class:`~app.fat16.parser.ParsedImage` and
    :class:`~app.fat16.editor.FatEditor` are volume-relative; this adapter maps
    them onto the whole-card file so the very same editing code can operate on
    an embedded FAT16 volume without knowing about the MBR.
    """

    def __init__(self, raw: BinaryIO, base: int, length: int | None = None):
        self.raw = raw
        self.base = base
        self.length = length
        self.raw.seek(base)

    # -- positioning ---------------------------------------------------
    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            pos = offset
        elif whence == 1:
            pos = self.tell() + offset
        elif whence == 2:
            if self.length is None:
                raise ValueError("relative end seek on an unbounded window")
            pos = self.length + offset
        else:  # pragma: no cover - defensive
            raise ValueError(f"invalid whence {whence}")
        self.raw.seek(self.base + pos)
        return pos

    def tell(self) -> int:
        return self.raw.tell() - self.base

    # -- data ----------------------------------------------------------
    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            if self.length is None:
                return self.raw.read(n)
            n = max(0, self.length - self.tell())
        elif self.length is not None:
            n = min(n, max(0, self.length - self.tell()))
        return self.raw.read(n)

    def write(self, data: bytes) -> int:
        return self.raw.write(data)

    # -- lifecycle -----------------------------------------------------
    def flush(self) -> None:
        self.raw.flush()

    def fileno(self) -> int:
        return self.raw.fileno()

    def close(self) -> None:
        self.raw.close()

    def __enter__(self) -> "Window":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
