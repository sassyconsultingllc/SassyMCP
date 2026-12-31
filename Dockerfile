# Copyright (c) 2026 Shane Smith / Sassy Consulting LLC
# Container image for the Docker MCP catalog. The gateway speaks MCP over stdio.

# Pinned by digest (multi-arch index, read from Docker Hub 2026-12-31; the
# tag was last pushed 2026-12-19). To move it: look up the new digest of
# python:3.12-slim-bookworm and change it here.
FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    SASSYMCP_HOME=/data \
    SASSYMCP_NO_UPDATE_CHECK=1 \
    SASSYMCP_LOAD_ALL=1

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY sassymcp ./sassymcp

RUN pip install --no-cache-dir . \
    && useradd --system --uid 10001 --home-dir /data --shell /usr/sbin/nologin sassymcp \
    && mkdir -p /data \
    && chown sassymcp:sassymcp /data \
    && chmod 0700 /data

WORKDIR /data
USER 10001:10001

LABEL org.opencontainers.image.title="SassyMCP" \
      org.opencontainers.image.source="https://github.com/sassyconsultingllc/SassyMCP" \
      org.opencontainers.image.description="SassyMCP stdio server for the Docker MCP catalog" \
      org.opencontainers.image.licenses="Apache-2.0"

# Docker MCP gateway attaches stdin/stdout. Logs stay on stderr.
ENTRYPOINT ["sassymcp", "--stdio"]
