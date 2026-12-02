FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY pyproject.toml requirements.txt ./
COPY job_hunter ./job_hunter
COPY alembic.ini ./alembic.ini
COPY migrations ./migrations
COPY scripts ./scripts
RUN chmod +x /app/scripts/container-entrypoint.sh
RUN python -m pip install --upgrade pip && python -m pip install .

RUN useradd --create-home --uid 10001 appuser && mkdir -p /app/data/private && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000 8501
CMD ["uvicorn", "job_hunter.api:app", "--host", "0.0.0.0", "--port", "8000"]
