# Two-stage build: the first stage has uv and compilers, the final image has
# only the virtualenv and our code. Smaller image, faster cold starts on Render.

FROM python:3.13-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv

# Compile bytecode at build time and copy (not link) packages so the venv is
# self-contained when it moves to the final stage.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never

WORKDIR /app
# Dependencies first, in their own layer: they change far less often than
# the source, so Docker can cache this step across most rebuilds.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
# Now the source. --no-editable installs the package properly into the venv.
COPY weather_mcp ./weather_mcp
RUN uv sync --frozen --no-dev --no-editable


FROM python:3.13-slim
# Never run as root in a container, even on a free tier.
RUN useradd --create-home --uid 1000 app
WORKDIR /app
COPY --from=builder --chown=app:app /app/.venv /app/.venv
USER app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1

# Render sets PORT; our Settings reads it. 8000 is just the local default.
EXPOSE 8000
CMD ["python", "-m", "weather_mcp.server"]
