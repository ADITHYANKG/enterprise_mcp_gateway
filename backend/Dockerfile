# syntax=docker/dockerfile:1

# Node.js is only needed at runtime for MCP servers launched with `npx`
# (filesystem, PostgreSQL, GitHub). It is copied from the official image.
FROM node:22-bookworm-slim AS node

FROM python:3.13-slim-bookworm AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
# requirements.lock is used as a constraints file: every package that gets
# installed is held to the version the test suite ran against, and entries
# that do not apply to this platform are ignored.
COPY requirements.lock pyproject.toml ./
COPY app ./app
COPY mcp_servers ./mcp_servers
RUN pip install --constraint requirements.lock .
# `uvx` launches Python-based MCP servers the same way `npx` launches Node ones.
RUN pip install "uv>=0.9,<1"

FROM python:3.13-slim-bookworm AS runtime
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH"

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && groupadd --system --gid 10001 gateway \
    && useradd --system --uid 10001 --gid gateway --create-home gateway \
    # The only directory filesystem MCP servers are pointed at by default.
    && mkdir -p /data && chown gateway:gateway /data

COPY --from=build /opt/venv /opt/venv
WORKDIR /app
# Migrations run from here (see the `migrate` service in docker-compose.yml).
COPY alembic.ini ./
COPY alembic ./alembic

USER gateway
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=5 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=2).status == 200 else 1)"]

# One worker: MCP connections and their supervisors live in this process.
# --proxy-headers is safe because the port is only reachable from the
# dashboard's nginx, which overwrites X-Forwarded-For.
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--forwarded-allow-ips", "*", "--no-server-header"]
