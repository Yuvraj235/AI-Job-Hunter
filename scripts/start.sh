#!/bin/sh
set -eu
cd "$(dirname "$0")/.."

if [ ! -f .env ]; then
  cp .env.example .env
  chmod 600 .env
  printf '%s\n' "Created .env from .env.example. Review local settings before use."
fi

mkdir -p data/private/reports data/private/resumes
chmod 700 data/private data/private/reports data/private/resumes
# The api container writes tailored CVs here (docker-compose.yml mounts it at /visible-cvs).
if [ ! -d "$HOME/Documents/Job Hunter/Tailored CVs" ]; then
  mkdir -p -m 700 "$HOME/Documents/Job Hunter" "$HOME/Documents/Job Hunter/Tailored CVs"
fi
export LOCAL_UID="$(id -u)"
export LOCAL_GID="$(id -g)"
docker compose up -d --build
docker compose ps
printf '%s\n' "Dashboard: http://localhost:8501 (sign in with the owner password)" \
  "API: http://localhost:8000 (bearer-token authenticated; interactive docs are disabled)" "n8n: http://localhost:5678" \
  "If the API refuses to start with a schema message, follow docs/DEPLOYMENT.md (back up, then migrate)."
