#!/bin/sh
# API container entrypoint.
#
# The database is never migrated implicitly. With RUN_MIGRATIONS=1 (an explicit, one-off
# deployment step; see docs/DEPLOYMENT.md) a verified online backup is taken first and the
# migration runs only if that backup succeeded. Otherwise the API starts as is and refuses to
# serve when the schema is not the revision the code needs (job_hunter.database.init_db).
set -eu
mkdir -p "${PRIVATE_DATA_DIR:-/app/data/private}"
if [ "${RUN_MIGRATIONS:-0}" = "1" ]; then
  python -m job_hunter.db_backup
  alembic upgrade head
fi
exec "$@"
