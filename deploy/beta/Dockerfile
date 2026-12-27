# syntax=docker/dockerfile:1
FROM ghcr.io/astral-sh/uv:0.12.7 AS uv
FROM python:3.14-slim AS api-build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --extra server --no-dev --no-install-project
COPY README.md ./
COPY src/avgrs ./src/avgrs
RUN uv sync --frozen --extra server --no-dev --no-editable

FROM python:3.14-slim AS api
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY --from=api-build /app/.venv /app/.venv
COPY deploy/beta/entrypoint.py deploy/beta/storage.py ./
USER 1000:1000
ENTRYPOINT ["python", "/app/entrypoint.py"]
CMD ["python", "-m", "avgrs.server", "--beta", "--sqlite-auth", "--host", "0.0.0.0", "--port", "8000", "--db-path", "/data/avgrs.sqlite3", "--blob-root", "/data/blobs"]

FROM node:24-alpine AS web-build
WORKDIR /app
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
ENV VITE_BETA=true
RUN npm run build

FROM caddy:2.10.2-alpine AS proxy
# All listeners use unprivileged ports. Drop the upstream binary's file
# capability so it can run with an empty capability bounding set.
RUN setcap -r /usr/bin/caddy
COPY --from=web-build /app/dist /srv
COPY deploy/beta/Caddyfile* deploy/beta/global.caddy deploy/beta/routes.caddy /etc/caddy/
USER 10001:10001
