# syntax=docker/dockerfile:1

FROM ghcr.io/astral-sh/uv:0.13.17 AS uv_bin

FROM python:3.12-slim AS builder

COPY --from=uv_bin /uv /uvx /usr/local/bin/

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev

FROM python:3.12-slim AS runtime

WORKDIR /app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

COPY --from=builder /app/.venv /app/.venv

CMD ["python", "-c", "import sys; print(f'DataPilot container baseline ready on Python {sys.version.split()[0]}')"]
