FROM python:3.11.18-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq-dev gcc libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Install pinned dependencies first so this layer is cached across code changes.
COPY requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock

COPY pyproject.toml .
COPY src ./src
COPY config ./config
COPY alembic ./alembic
COPY alembic.ini .
COPY powerbi ./powerbi
COPY scripts/api-entrypoint.sh /app/scripts/api-entrypoint.sh

RUN pip install --no-cache-dir --no-deps . && pip check
RUN python -c "import xgboost"
RUN chmod +x /app/scripts/api-entrypoint.sh

EXPOSE 8000

ENTRYPOINT ["/app/scripts/api-entrypoint.sh"]
CMD ["sh", "-c", "uvicorn chiron.api.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
