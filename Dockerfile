FROM node:22-alpine AS web-builder
WORKDIR /build/web

COPY web/package*.json ./
RUN if [ -f package-lock.json ]; then npm ci; else npm install; fi
COPY web/ ./
RUN npm run build \
    && if [ -f ../src/muse_connect/web/static/index.html ]; then \
         mv ../src/muse_connect/web/static /web-static; \
       else \
         mv dist /web-static; \
       fi \
    && test -f /web-static/index.html

FROM python:3.11-slim
WORKDIR /app

ARG INSTALL_FFMPEG=false

ENV PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH" \
    MUSE_CONNECT_DATA_DIR=/app/data \
    MUSE_CONNECT_STATIC_DIR=/app/src/muse_connect/web/static \
    MUSE_CONNECT_SELF_UPDATE_DIR=/app/.venv

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
       $(if [ "$INSTALL_FFMPEG" = "true" ]; then echo ffmpeg; fi) \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 muse \
    && useradd --uid 10001 --gid muse --create-home muse \
    && install -d -o muse -g muse -m 0700 /app/data \
    && python -m venv /app/.venv

COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/
RUN /app/.venv/bin/pip install --no-cache-dir .
COPY --from=web-builder /web-static/ /app/src/muse_connect/web/static/
RUN chown -R muse:muse /app/.venv /app/src/muse_connect/web/static

USER muse
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
    CMD curl --noproxy '*' --fail --silent --show-error http://127.0.0.1:8080/healthz || exit 1
CMD ["muse-connect", "run"]
