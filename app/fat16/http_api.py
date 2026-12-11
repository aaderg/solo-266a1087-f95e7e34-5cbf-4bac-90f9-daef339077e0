"""HTTP API for FAT16 validation, inspection, streaming I/O and compaction."""

from __future__ import annotations

import hashlib
import json
import os
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import parse_qs, urlsplit

from . import geometry as G
from .editor import COPY_CHUNK
from .errors import FatError, NotFoundError
from .resize import resize_disk
from .store import DiskStore

DISK_RE = r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}"
FILE_PATH_RE = re.compile(r"^/disks/(?P<disk>" + DISK_RE + r")/files(?P<rest>/.*)?$")


class ApiHandler(BaseHTTPRequestHandler):
    server_version = "Fat16Api/1.0"
    store: DiskStore  # injected by make_server

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def log_message(self, fmt: str, *args) -> None:  # quiet by default
        if getattr(self.server, "quiet", True):
            return
        super().log_message(fmt, *args)

    def send_json(self, status: int, payload: dict | list) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, exc: FatError,
                        status: int = HTTPStatus.UNPROCESSABLE_ENTITY) -> None:
        self.send_json(status, exc.to_dict())

    def send_raw_error(self, status: int, code: str, detail: str) -> None:
        self.send_json(status, {"error": code, "detail": detail})

    def query(self) -> dict[str, str]:
        q = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        return {k: v[-1] for k, v in q.items()}

    def read_body_stream(self):
        return self.rfile

    def content_length(self) -> Optional[int]:
        raw = self.headers.get("Content-Length")
        if raw is None:
            return None
        try:
            value = int(raw)
        except ValueError:
            return None
        return value if value >= 0 else None

    class _LimitedReader:
        def __init__(self, rfile, limit: Optional[int]):
            self.rfile = rfile
            self.remaining = limit

        def read(self, n: int) -> bytes:
            if self.remaining is None:
                return self.rfile.read(n)
            if self.remaining <= 0:
                return b""
            chunk = self.rfile.read(min(n, self.remaining))
            self.remaining -= len(chunk)
            return chunk

    # ------------------------------------------------------------------
    # Routing
    # ------------------------------------------------------------------
    def do_GET(self) -> None:
        try:
            self._route_get()
        except FatError as exc:
            status = HTTPStatus.NOT_FOUND if exc.code == "not_found" else (
                HTTPStatus.UNPROCESSABLE_ENTITY
            )
            self.send_error_json(exc, status)
        except (ValueError, KeyError) as exc:
            self.send_raw_error(
                HTTPStatus.BAD_REQUEST, "bad_request", str(exc),
            )

    def do_POST(self) -> None:
        try:
            self._route_post()
        except FatError as exc:
            status = HTTPStatus.NOT_FOUND if exc.code == "not_found" else (
                HTTPStatus.CONFLICT if exc.code == "conflict"
                else HTTPStatus.BAD_REQUEST if exc.code == "bad_request"
                else HTTPStatus.UNPROCESSABLE_ENTITY
            )
            self.send_error_json(exc, status)
        except (ValueError, KeyError) as exc:
            self.send_raw_error(
                HTTPStatus.BAD_REQUEST, "bad_request", str(exc),
            )

    def do_DELETE(self) -> None:
        try:
            self._route_delete()
        except FatError as exc:
            status = HTTPStatus.NOT_FOUND if exc.code == "not_found" else (
                HTTPStatus.BAD_REQUEST if exc.code == "bad_request"
                else HTTPStatus.UNPROCESSABLE_ENTITY
            )
            self.send_error_json(exc, status)

    # ------------------------------------------------------------------
    # GET routes
    # ------------------------------------------------------------------
    def _route_get(self) -> None:
        parts = [p for p in urlsplit(self.path).path.split("/") if p]
        # /health
        if parts == ["health"]:
            self.send_json(HTTPStatus.OK, {"status": "ok"})
            return
        # /disks
        if parts == ["disks"]:
            self.send_json(HTTPStatus.OK, {"disks": self.store.list_disks()})
            return
        # /disks/{name}
        if len(parts) == 2 and parts[0] == "disks":
            with self.store.read_parsed(parts[1]) as (h, parsed):
                self.send_json(HTTPStatus.OK,
                               self._disk_info(parts[1], h, parsed))
            return
        # /disks/{name}/stats
        if len(parts) == 3 and parts[0] == "disks" and parts[2] == "stats":
            with self.store.read_parsed(parts[1]) as (h, parsed):
                self.send_json(HTTPStatus.OK, parsed.stats())
            return
        # /disks/{name}/tree
        if len(parts) == 3 and parts[0] == "disks" and parts[2] == "tree":
            with self.store.read_parsed(parts[1]) as (h, parsed):
                self.send_json(HTTPStatus.OK, parsed.tree())
            return
        # /disks/{name}/sha256
        if len(parts) == 3 and parts[0] == "disks" and parts[2] == "sha256":
            self._handle_disk_sha256(parts[1])
            return
        # /disks/{name}/export
        if len(parts) == 3 and parts[0] == "disks" and parts[2] == "export":
            self._handle_export(parts[1])
            return
        # /disks/{name}/files/...
        m = FILE_PATH_RE.match(urlsplit(self.path).path)
        if m and m.group("rest"):
            self._handle_read_file(m.group("disk"), m.group("rest")[1:])
            return
        self.send_raw_error(HTTPStatus.NOT_FOUND, "not_found", "unknown route")

    def _disk_info(self, name: str, h, parsed) -> dict:
        st = os.stat(h.path)
        info = {
            "name": name,
            "size_bytes": st.st_size,
            "geometry": {
                "bytes_per_sector": parsed.geo.bytes_per_sector,
                "sectors_per_cluster": parsed.geo.sectors_per_cluster,
                "bytes_per_cluster": parsed.geo.bytes_per_cluster,
                "total_sectors": parsed.geo.total_sectors,
                "reserved_sectors": parsed.geo.reserved_sectors,
                "num_fats": parsed.geo.num_fats,
                "fat_size_sectors": parsed.geo.fat_size_sectors,
                "root_entries": parsed.geo.root_entries,
                "media": f"0x{parsed.geo.media:02X}",
            },
            "volume_offset": getattr(parsed, "base_offset", 0),
        }
        info.update(parsed.stats())
        card = getattr(parsed, "card", None)
        if card is not None:
            info["card"] = card.summary()
        return info

    def _handle_disk_sha256(self, name: str) -> None:
        h, f, size = self.store.export_stream(name)
        try:
            digest = hashlib.sha256()
            while True:
                chunk = f.read(COPY_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
        finally:
            f.close()
            h.lock.release_read()
        self.send_json(HTTPStatus.OK, {
            "name": name,
            "size": size,
            "sha256": digest.hexdigest(),
        })

    def _handle_export(self, name: str) -> None:
        # Lock is acquired before opening and released only after the last byte,
        # so concurrent exports all see the same starting disk state.
        h, f, size = self.store.export_stream(name)
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="{name}.img"',
            )
            self.end_headers()
            while True:
                chunk = f.read(COPY_CHUNK)
                if not chunk:
                    break
                self.wfile.write(chunk)
            self.wfile.flush()
        finally:
            f.close()
            h.lock.release_read()

    def _handle_read_file(self, name: str, raw_path: str) -> None:
        components = G.split_path(raw_path)
        if not components:
            self.send_raw_error(
                HTTPStatus.BAD_REQUEST, "bad_request",
                "a file path is required, e.g. /files/DIR/FILE.TXT",
            )
            return
        want_hash = self.query().get("sha256") == "1"
        with self.store.read_parsed(name) as (h, parsed):
            entry = parsed.resolve(components)
            if entry.is_dir:
                self.send_raw_error(
                    HTTPStatus.BAD_REQUEST, "not_a_file",
                    f"{'/'.join(components)} is a directory",
                )
                return
            editor = self._read_only_editor(h, parsed)
            try:
                digest = hashlib.sha256()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(entry.file_size))
                self.end_headers()
                for chunk in editor.read_file_chunks(entry):
                    if want_hash:
                        digest.update(chunk)
                    self.wfile.write(chunk)
                self.wfile.flush()
                if want_hash:
                    # trailer carries the digest without buffering the body
                    self.wfile.write(
                        b"\n# sha256=" + digest.hexdigest().encode("ascii")
                    )
                    self.wfile.flush()
            finally:
                editor.raw.close()
                editor.f = None
                editor.raw = None

    def _read_only_editor(self, h, parsed):
        editor = h.open_editor(parsed)
        editor.raw = open(h.path, "rb")
        if editor.base:
            from .io_util import Window
            editor.f = Window(editor.raw, editor.base)
        else:
            editor.f = editor.raw
        editor.tmp_path = None
        return editor

    # ------------------------------------------------------------------
    # POST routes
    # ------------------------------------------------------------------
    def _route_post(self) -> None:
        parts = [p for p in urlsplit(self.path).path.split("/") if p]
        # /disks/{name}/import
        if len(parts) == 3 and parts[0] == "disks" and parts[2] == "import":
            self._handle_import(parts[1])
            return
        # /disks/{name}/compact
        if len(parts) == 3 and parts[0] == "disks" and parts[2] == "compact":
            self._handle_compact(parts[1])
            return
        # /disks/{name}/resize
        if len(parts) == 3 and parts[0] == "disks" and parts[2] == "resize":
            self._handle_resize(parts[1])
            return
        # /disks/{name}/directories/...
        if (len(parts) >= 4 and parts[0] == "disks"
                and parts[2] == "directories"):
            self._handle_mkdir(parts[1], "/".join(parts[3:]))
            return
        # /disks/{name}/files/...
        m = FILE_PATH_RE.match(urlsplit(self.path).path)
        if m and m.group("rest"):
            self._handle_write_file(m.group("disk"), m.group("rest")[1:])
            return
        self.send_raw_error(HTTPStatus.NOT_FOUND, "not_found", "unknown route")

    def _handle_import(self, name: str) -> None:
        length = self.content_length()
        if length is None:
            self.send_raw_error(
                HTTPStatus.LENGTH_REQUIRED, "length_required",
                "Content-Length is required for image import",
            )
            return
        overwrite = self.query().get("overwrite") == "1"
        reader = self._LimitedReader(self.rfile, length)
        result = self.store.import_image(name, reader, length, overwrite)
        self.send_json(HTTPStatus.CREATED, result)

    def _handle_compact(self, name: str) -> None:
        with self.store.write_editor(name) as (h, editor, parsed):
            try:
                editor.begin()
                before = parsed.stats()
                editor.compact()
                editor.commit()
            except Exception:
                editor.rollback()
                raise
            after = editor.parsed.stats()
        self.send_json(HTTPStatus.OK, {"before": before, "after": after})

    def _resize_request(self, parsed) -> int:
        """Read the requested FAT16 volume size in 512-byte sectors."""
        values: dict[str, str] = dict(self.query())
        length = self.content_length() or 0
        if length:
            if length > 64 * 1024:
                raise FatError("resize request body is too large",
                               code="bad_request")
            body = self.rfile.read(length)
            try:
                payload = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise FatError(f"invalid resize request body: {exc}",
                               code="bad_request")
            if not isinstance(payload, dict):
                raise FatError("resize request body must be a JSON object",
                               code="bad_request")
            for key in ("sectors", "clusters", "size_bytes"):
                if key in payload:
                    values[key] = str(payload[key])
        for key in ("sectors", "total_sectors"):
            if key in values:
                return self._positive_int(values[key], key)
        if "clusters" in values:
            clusters = self._positive_int(values["clusters"], "clusters")
            geo = parsed.geo
            # Round up so the resulting volume holds at least ``clusters``
            # data clusters even when the FAT has to grow.
            root_sectors = geo.root_dir_sectors
            fat = max(1, geo.fat_size_sectors)
            spc = geo.sectors_per_cluster
            for _ in range(32):
                sectors = (
                    geo.reserved_sectors + geo.num_fats * fat + root_sectors
                    + clusters * spc
                )
                layout = G.layout_for_sectors(
                    sectors, geo.bytes_per_sector, spc, geo.reserved_sectors,
                    geo.num_fats, geo.root_entries, fat_sectors_override=fat,
                )
                fat = layout["fat_size_sectors"]
                if layout["total_clusters"] >= clusters:
                    return sectors
            raise FatError(
                f"cannot express {clusters} clusters as a FAT16 volume",
                code="bad_request",
            )
        if "size_bytes" in values:
            size = self._positive_int(values["size_bytes"], "size_bytes")
            if size % 512:
                raise FatError(
                    "size_bytes must be a multiple of 512", code="bad_request",
                )
            return size // 512
        raise FatError(
            "resize requires ?sectors=N (or clusters=/size_bytes=)",
            code="bad_request",
        )

    @staticmethod
    def _positive_int(raw: str, field: str) -> int:
        try:
            value = int(raw, 10)
        except (TypeError, ValueError):
            raise FatError(f"{field} must be an integer", code="bad_request")
        if value <= 0:
            raise FatError(f"{field} must be positive", code="bad_request")
        return value

    def _handle_resize(self, name: str) -> None:
        with self.store.write_editor(name) as (h, editor, parsed):
            target = self._resize_request(parsed)
            result = resize_disk(h.path, parsed, target)
        self.send_json(HTTPStatus.OK, result)

    def _handle_mkdir(self, name: str, raw_path: str) -> None:
        components = G.split_path(raw_path)
        if not components:
            self.send_raw_error(
                HTTPStatus.BAD_REQUEST, "bad_request", "directory path required",
            )
            return
        with self.store.write_editor(name) as (h, editor, parsed):
            try:
                editor.begin()
                head = editor.create_directory(components)
                editor.commit()
            except Exception:
                editor.rollback()
                raise
        self.send_json(HTTPStatus.CREATED, {
            "path": "/" + "/".join(components),
            "first_cluster": head,
        })

    def _handle_write_file(self, name: str, raw_path: str) -> None:
        components = G.split_path(raw_path)
        if not components:
            self.send_raw_error(
                HTTPStatus.BAD_REQUEST, "bad_request", "file path required",
            )
            return
        length = self.content_length()
        if length is None:
            self.send_raw_error(
                HTTPStatus.LENGTH_REQUIRED, "length_required",
                "Content-Length is required for file writes",
            )
            return
        contiguous = self.query().get("contiguous") == "1"
        with self.store.write_editor(name) as (h, editor, parsed):
            try:
                editor.begin()
                reader = self._LimitedReader(self.rfile, length)
                result = editor.write_file(
                    components, reader.read, length, contiguous,
                )
                # make sure the upload consumed exactly Content-Length bytes
                tail = reader.read(1)
                if tail:
                    raise FatError(
                        "upload body contains more bytes than Content-Length",
                        code="bad_request",
                    )
                editor.commit()
            except Exception:
                editor.rollback()
                raise
            stats = editor.parsed.stats()
        result["stats"] = stats
        self.send_json(HTTPStatus.CREATED, result)

    # ------------------------------------------------------------------
    # DELETE routes
    # ------------------------------------------------------------------
    def _route_delete(self) -> None:
        parts = [p for p in urlsplit(self.path).path.split("/") if p]
        if len(parts) == 2 and parts[0] == "disks":
            self.store.delete_disk(parts[1])
            self.send_json(HTTPStatus.OK, {"deleted": parts[1]})
            return
        m = FILE_PATH_RE.match(urlsplit(self.path).path)
        if m and m.group("rest"):
            self._handle_delete_file(m.group("disk"), m.group("rest")[1:])
            return
        self.send_raw_error(HTTPStatus.NOT_FOUND, "not_found", "unknown route")

    def _handle_delete_file(self, name: str, raw_path: str) -> None:
        components = G.split_path(raw_path)
        if not components:
            self.send_raw_error(
                HTTPStatus.BAD_REQUEST, "bad_request", "file path required",
            )
            return
        with self.store.write_editor(name) as (h, editor, parsed):
            try:
                editor.begin()
                editor.delete_entry(components)
                editor.commit()
            except Exception:
                editor.rollback()
                raise
            stats = editor.parsed.stats()
        self.send_json(HTTPStatus.OK, {
            "deleted": "/" + "/".join(components),
            "stats": stats,
        })


def make_server(host: str, port: int, data_dir: str) -> ThreadingHTTPServer:
    store = DiskStore(data_dir)
    handler = ApiHandler
    handler.store = store
    server = ThreadingHTTPServer((host, port), handler)
    server.quiet = True
    return server
