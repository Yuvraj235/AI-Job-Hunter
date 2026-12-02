# Troubleshooting

| Problem | Check / fix |
| --- | --- |
| Dashboard says the API is unavailable | `docker compose ps`; start OrbStack; `./scripts/start.sh`; `docker logs jobagent-api-1` |
| Code changes not visible | Rebuild: `LOCAL_UID=$(id -u) LOCAL_GID=$(id -g) docker compose build api dashboard && docker compose up -d api dashboard`. Confirm with `docker exec jobagent-api-1 grep -c <new symbol> /app/job_hunter/<file>.py` |
| Migration error on start | `docker logs jobagent-api-1 \| grep alembic`; restore the latest backup (see `docs/SECURITY.md`) |
| No 08:00 run | Mac asleep/off or OrbStack not running. `.venv/bin/python scripts/healthcheck.py`; install the launchd recovery job (`docs/SCHEDULER.md`); check the n8n executions list |
| Scan returns 423 | Emergency stop is on (dashboard sidebar) |
| A source shows failures | **Source health** tab / `GET /api/v1/sources/health` shows the last error. 429 = rate limited (retried with backoff); repeated 403/404 usually means the feed changed — use the `source-adapter-builder` dev subagent |
| Strong eligible job but no packet | Job detail shows the blocking gate. Most common: "no verified application URL" — paste the employer's own application page, or **Recheck** (`POST /api/v1/jobs/<id>/recheck`) |
| Packet disappeared from the queue | It was withdrawn because a gate failed later (reason in *Next action*), or you dismissed it |
| Eligibility looks wrong | Job detail shows the exact quote and source URL. Report the posting text; rules live in `job_hunter/policy.py` with tests in `tests/test_policy.py`. Unknown is intentional when evidence is missing |
| Company research "no_safe_official_url" | The listing had no employer-named website link; the system never guesses domains |
| Form assistant can't find the CV | Tailored CVs are in the Docker volume; pass `--cv` with a host path under `data/private/` (download it from the dashboard first) |
| Form assistant stops | CAPTCHA, login or unanswered required fields — finish manually at the printed URL; this is by design |
| Gmail errors | See `docs/GMAIL_SETUP.md` |
| Tests | `.venv/bin/python -m pytest -q` and `.venv/bin/ruff check .` (no network needed) |
