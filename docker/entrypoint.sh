#!/bin/sh
# Container entrypoint: optionally seed the persistent volume with the valid
# sample images, then exec the API server.
set -eu

DATA_DIR="${FAT16_DATA_DIR:-/data}"
mkdir -p "$DATA_DIR"

if [ "${FAT16_SEED_SAMPLES:-0}" = "1" ]; then
    echo "Seeding sample disks into $DATA_DIR (existing disks are kept)..."
    for img in /samples/valid-*.img; do
        [ -e "$img" ] || continue
        name="$(basename "$img" .img)"
        dest="$DATA_DIR/$name.img"
        if [ ! -e "$dest" ]; then
            cp "$img" "$dest"
            echo "  seeded $name"
        fi
    done
fi

exec python -m app.main
