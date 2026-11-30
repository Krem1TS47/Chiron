FROM python:3.11.18-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1

# Install pinned dependencies first so this layer is cached across code changes.
COPY requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock

COPY pyproject.toml alembic.ini ./
COPY src ./src
COPY alembic ./alembic
COPY scripts/api-entrypoint.sh ./scripts/api-entrypoint.sh
RUN pip install --no-cache-dir --no-deps . && pip check

EXPOSE 8000

ENTRYPOINT ["sh", "/app/scripts/api-entrypoint.sh"]
