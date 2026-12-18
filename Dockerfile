# syntax=docker/dockerfile:1

FROM ghcr.io/astral-sh/uv:0.13.17 AS uv_bin

FROM python:3.12-slim AS builder

COPY --from=uv_bin /uv /uvx /usr/local/bin/

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM python:3.12-slim AS runtime

WORKDIR /app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

COPY --from=builder /app/.venv /app/.venv

CMD ["python", "-c", "import datapilot, sys; print(f'DataPilot {datapilot.__version__} ready on Python {sys.version.split()[0]}')"]
