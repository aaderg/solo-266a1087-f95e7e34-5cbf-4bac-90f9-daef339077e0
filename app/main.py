"""HTTP service entrypoint."""

from __future__ import annotations

import os
import signal
import sys

from .fat16.http_api import make_server


def main() -> int:
    host = os.environ.get("FAT16_HOST", "0.0.0.0")
    port = int(os.environ.get("FAT16_PORT", "8080"))
    data_dir = os.environ.get("FAT16_DATA_DIR", "/data")
    server = make_server(host, port, data_dir)

    def _shutdown(signum, frame):
        # ThreadingHTTPServer.shutdown() must run from another thread; use
        # sys.exit which raises in the main loop and closes the socket.
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    print(f"FAT16 API listening on {host}:{port}, data dir {data_dir}", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
