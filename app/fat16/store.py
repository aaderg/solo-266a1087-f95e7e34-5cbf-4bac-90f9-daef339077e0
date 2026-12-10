"""Persistent disk store: validation on import, per-disk locks and safe files."""

from __future__ import annotations

import os
import re
import tempfile
from typing import BinaryIO, Optional

from .editor import COPY_CHUNK, FatEditor
from .errors import FatError, NameError
from .locking import RWLock
from .parser import ParsedImage, parse_image

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
DISK_SUFFIX = ".img"
TMP_PREFIX = ".fat16-tx-"


class DiskHandle:
    def __init__(self, name: str, path: str):
        self.name = name
        self.path = path
        self.lock = RWLock()


class DiskStore:
    def __init__(self, directory: str):
        self.directory = os.path.abspath(directory)
        os.makedirs(self.directory, exist_ok=True)
        self._handles: dict[str, DiskHandle] = {}
        self._guard = __import__("threading").Lock()
        self._cleanup_temp_files()

    # ------------------------------------------------------------------
    def _cleanup_temp_files(self) -> None:
        """Remove leftovers of transactions interrupted by a hard stop."""
        for entry in os.listdir(self.directory):
            if entry.startswith(TMP_PREFIX):
                try:
                    os.unlink(os.path.join(self.directory, entry))
                except OSError:
                    pass

    @staticmethod
    def validate_name(name: str) -> str:
        if not _NAME_RE.match(name):
            raise NameError(
                "disk name must be 1-63 chars, start with a letter or digit "
                "and contain only letters, digits, dot, underscore or dash",
            )
        if name.endswith(".img"):
            raise NameError("do not include the .img suffix in the disk name")
        return name

    def _path_for(self, name: str) -> str:
        return os.path.join(self.directory, name + DISK_SUFFIX)

    def handle(self, name: str) -> DiskHandle:
        self.validate_name(name)
        with self._guard:
            h = self._handles.get(name)
            if h is None:
                path = self._path_for(name)
                if not os.path.exists(path):
                    raise FatError(
                        f"disk {name!r} does not exist", code="not_found",
                    )
                h = DiskHandle(name, path)
                self._handles[name] = h
            return h

    def list_disks(self) -> list[dict]:
        out = []
        for entry in sorted(os.listdir(self.directory)):
            if not entry.endswith(DISK_SUFFIX) or entry.startswith("."):
                continue
            name = entry[: -len(DISK_SUFFIX)]
            path = os.path.join(self.directory, entry)
            st = os.stat(path)
            out.append({
                "name": name,
                "size": st.st_size,
                "modified": int(st.st_mtime),
            })
        return out

    def exists(self, name: str) -> bool:
        return os.path.exists(self._path_for(name))

    # ------------------------------------------------------------------
    def parse(self, name: str) -> tuple[DiskHandle, ParsedImage]:
        h = self.handle(name)
        with open(h.path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            parsed = parse_image(f, size)
        return h, parsed

    def open_editor(self, name: str) -> tuple[DiskHandle, FatEditor, ParsedImage]:
        h = self.handle(name)
        with open(h.path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            parsed = parse_image(f, size)
        return h, FatEditor(h.path, parsed), parsed

    # ------------------------------------------------------------------
    def import_image(
        self,
        name: str,
        reader: BinaryIO,
        declared_size: Optional[int] = None,
        overwrite: bool = False,
    ) -> dict:
        """Stream an upload into a temp file, validate, then atomically publish.

        On validation failure the temp file is deleted, any previously stored
        image is untouched and the service keeps running.
        """
        self.validate_name(name)
        final_path = self._path_for(name)
        if os.path.exists(final_path) and not overwrite:
            raise FatError(
                f"disk {name!r} already exists", code="conflict",
            )
        fd, tmp_path = tempfile.mkstemp(prefix=".fat16-import-", dir=self.directory)
        bytes_seen = 0
        try:
            with os.fdopen(fd, "wb") as dst:
                while True:
                    chunk = reader.read(COPY_CHUNK)
                    if not chunk:
                        break
                    dst.write(chunk)
                    bytes_seen += len(chunk)
                    if declared_size is not None and bytes_seen > declared_size:
                        raise FatError(
                            "uploaded image exceeds declared content length",
                            code="truncated_image",
                        )
                dst.flush()
                os.fsync(dst.fileno())
            # full validation before anything is published
            with open(tmp_path, "rb") as check:
                parsed = parse_image(check, bytes_seen)
            os.replace(tmp_path, final_path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
            raise
        with self._guard:
            self._handles.pop(name, None)
        return {
            "name": name,
            "size": bytes_seen,
            "stats": parsed.stats(),
        }

    def delete_disk(self, name: str) -> None:
        h = self.handle(name)
        with h.lock.write_lock():
            os.unlink(h.path)
            with self._guard:
                self._handles.pop(name, None)

    def export_stream(self, name: str):
        """Return (file object, size) holding a read lock for the whole export."""
        h = self.handle(name)
        h.lock.acquire_read()
        try:
            f = open(h.path, "rb")
            size = os.fstat(f.fileno()).st_size
            return h, f, size
        except Exception:
            h.lock.release_read()
            raise
