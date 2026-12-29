# syntax=docker/dockerfile:1.7
# The interface for OpenCode: terminal or openchamber. It selects the last stage.
ARG CCX_UI=terminal
# The official image is the authoritative OpenCode version. Its Alpine/musl
# runtime cannot use all Graphify/PyMilvus binary wheels, so use the same official
# npm release in a glibc runtime. See docs/architecture.md for this explicit deviation.
ARG OPENCODE_IMAGE=ghcr.io/anomalyco/opencode:2.6.7
FROM ${OPENCODE_IMAGE} AS opencode-release
RUN opencode --version | grep -Eo '[0-9]+\.[0-9]+\.[0-9]+' > /opencode-version

# OpenChamber (ccx open --ui openchamber) needs a newer Node than the one projects get. Its
# install scripts only rebuild binaries that its packages already include.
FROM node:24.24.0-bookworm-slim AS openchamber
ARG OPENCHAMBER_VERSION=2.12.1
WORKDIR /opt/openchamber
COPY src/ccx/assets/openchamber/package.json src/ccx/assets/openchamber/package-lock.json ./
RUN test "$OPENCHAMBER_VERSION" = "2.12.1" \
 && npm ci --omit=dev --ignore-scripts \
 && mkdir bin && cp /usr/local/bin/node bin/node

# GitLab's command line client, for reviews of merge requests. The checksums belong to this version.
FROM python:3.12.10-slim-bookworm AS glab-amd64
ADD --checksum=sha256:0147da1669cc0833533cc31d444294a9cac14577637eb181a327383c7a063893 https://gitlab.com/gitlab-org/cli/-/releases/v1.141.0/downloads/glab_1.141.0_linux_amd64.tar.gz /tmp/glab.tar.gz
FROM python:3.12.10-slim-bookworm AS glab-arm64
ADD --checksum=sha256:0ecd71faac5a744fbf0abd35224d2bda3a008f6211effd7190020c1f461d0e5e https://gitlab.com/gitlab-org/cli/-/releases/v1.141.0/downloads/glab_1.141.0_linux_arm64.tar.gz /tmp/glab.tar.gz
# BuildKit sets TARGETARCH. An ARG line for it would make it empty.
FROM glab-${TARGETARCH} AS glab
RUN tar -xzf /tmp/glab.tar.gz -C /usr/local bin/glab

FROM node:22.22.3-bookworm-slim AS node
FROM ghcr.io/astral-sh/uv:0.6.14 AS uv
FROM python:3.12.10-slim-bookworm AS runtime
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY --from=uv /uv /usr/local/bin/uv
COPY --from=glab /usr/local/bin/glab /usr/local/bin/glab
COPY --from=opencode-release /opencode-version /tmp/opencode-version
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && apt-get update && apt-get install -y --no-install-recommends \
      git ripgrep ca-certificates build-essential \
 && rm -rf /var/lib/apt/lists/*
ARG GRAPHIFY_VERSION=0.9.83
ARG CLAUDE_CONTEXT_VERSION=0.1.15
# The context tools to install: both, claude-context, graphify or none.
ARG CCX_TOOLS=both
ARG CCX_UID=1000
ARG CCX_GID=1000
WORKDIR /opt/ccx
COPY src/ccx/assets/package.json src/ccx/assets/package-lock.json ./
RUN test "$CLAUDE_CONTEXT_VERSION" = "0.1.15" \
 && case "$CCX_TOOLS" in \
      both|claude-context) npm ci --omit=dev ;; \
      graphify|none) rm package.json package-lock.json ;; \
      *) echo "Unknown CCX_TOOLS: $CCX_TOOLS" >&2; exit 1 ;; \
    esac \
 && npm install -g "@opencode/cli@$(cat /tmp/opencode-version)" \
 && test "$(opencode --version)" = "opencode v$(cat /tmp/opencode-version)"
COPY src/ccx/assets/requirements-container*.txt /tmp/requirements/
RUN test "$GRAPHIFY_VERSION" = "0.9.83" \
 && uv venv /opt/venv \
 && if [ "$CCX_TOOLS" = both ]; then file=requirements-container.txt; \
    else file="requirements-container-$CCX_TOOLS.txt"; fi \
 && uv pip install --python /opt/venv/bin/python --require-hashes -r "/tmp/requirements/$file"
ENV PATH="/opt/venv/bin:${PATH}" PYTHONPATH=/opt/ccx \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/home/ccx NODE_ENV=production
COPY src/ccx /opt/ccx/ccx
# The root file system is read-only at run time; keep the pinned version for prepare_home.
RUN cp /tmp/opencode-version /opt/ccx/opencode-version \
 && printf '%s\n' '#!/bin/sh' \
      '# -P keeps Python from importing modules of the repository.' \
      'PYTHONPATH=/opt/ccx exec /opt/venv/bin/python -P -m ccx.runtime.merge_request "$@"' \
      > /usr/local/bin/ccx-mr && chmod 755 /usr/local/bin/ccx-mr
# UID/GID mapping prevents root-owned files in the host repository.
RUN test "$CCX_UID" -ne 0 && test "$CCX_GID" -ne 0 \
 && (getent group "$CCX_GID" || groupadd -g "$CCX_GID" ccx) \
 && useradd --uid "$CCX_UID" --gid "$CCX_GID" --create-home --home-dir /home/ccx ccx \
 && mkdir -p /workspace /home/ccx/.ccx /home/ccx/.context \
 && chown -R "$CCX_UID:$CCX_GID" /home/ccx
USER ccx
WORKDIR /workspace
ENTRYPOINT []
CMD ["opencode"]

FROM runtime AS ui-terminal

FROM runtime AS ui-openchamber
COPY --from=openchamber /opt/openchamber /opt/openchamber

FROM ui-${CCX_UI}
