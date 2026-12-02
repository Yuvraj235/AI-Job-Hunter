#!/bin/sh
set -eu
mkdir -p "${PRIVATE_DATA_DIR:-/app/data/private}"
alembic upgrade head
exec "$@"
