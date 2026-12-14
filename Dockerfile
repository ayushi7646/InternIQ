# Lean CPU image: no torch, no build toolchain at runtime.
FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY alembic.ini pyproject.toml ./
COPY app ./app
COPY auth ./auth
COPY core ./core
COPY db ./db
COPY llm ./llm
COPY screening ./screening
COPY worker ./worker
COPY scripts/__init__.py scripts/seed.py ./scripts/
COPY data/jobs ./data/jobs

RUN useradd --create-home --uid 10001 appuser
USER appuser

EXPOSE 8000
CMD ["sh", "-c", "uvicorn app.main:create_app --factory --host 0.0.0.0 --port ${PORT:-8000} --no-access-log"]
