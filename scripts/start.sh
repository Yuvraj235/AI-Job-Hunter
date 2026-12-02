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
export LOCAL_UID="$(id -u)"
export LOCAL_GID="$(id -g)"
docker compose up -d --build
docker compose ps
printf '%s\n' "Dashboard: http://localhost:8501" "API docs: http://localhost:8000/docs" "n8n: http://localhost:5678"
