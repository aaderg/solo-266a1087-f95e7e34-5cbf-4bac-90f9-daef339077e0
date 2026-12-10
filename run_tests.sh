#!/usr/bin/env bash
# Regenerate sample images and run every test suite. Pure standard library.
set -euo pipefail

cd "$(dirname "$0")"

PYTHON="${PYTHON:-python3}"

echo "== Generating sample images =="
"$PYTHON" -I scripts/make_samples.py samples

echo "== Core FAT16 unit tests =="
"$PYTHON" -I tests/test_fat16.py

echo "== HTTP API integration tests =="
"$PYTHON" -I tests/test_http_api.py

echo "== Crash-consistency and bounded-memory tests =="
"$PYTHON" -I tests/test_reliability.py

echo "All test suites passed."
