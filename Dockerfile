# Mirrorbase: the MCP server and the hourly sync in one process.
FROM python:3.13-slim AS base

ARG GITLEAKS_VERSION=8.30.1
ARG TARGETARCH

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

# gitleaks, checked against the release's own checksums.
RUN set -eu; \
    case "${TARGETARCH:-amd64}" in amd64) arch=x64 ;; arm64) arch=arm64 ;; *) echo "unsupported arch" >&2; exit 1 ;; esac; \
    base="https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}"; \
    file="gitleaks_${GITLEAKS_VERSION}_linux_${arch}.tar.gz"; \
    cd /tmp; \
    curl -fsSLO "${base}/${file}"; \
    curl -fsSLO "${base}/gitleaks_${GITLEAKS_VERSION}_checksums.txt"; \
    grep " ${file}\$" "gitleaks_${GITLEAKS_VERSION}_checksums.txt" | sha256sum -c -; \
    tar -xzf "${file}" -C /usr/local/bin gitleaks; \
    rm -f /tmp/gitleaks*

COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /usr/local/bin/uv

RUN useradd --create-home --uid 10001 app && mkdir -p /data && chown app /data
USER app
WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY --chown=app pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY --chown=app src ./src
RUN uv sync --frozen --no-dev

# Download the tree-sitter grammars at build time, so the running server never needs
# the internet and no code is ever sent anywhere.
RUN uv run --no-sync python -c "import tree_sitter_language_pack as t; [t.get_language(n) for n in ('typescript','tsx','javascript','java','python','kotlin')]"

# Hybrid search is off by default (docs/adr/0002-hybrid-search.md). To turn it on, build with
# --build-arg DENSE_MODEL=jinaai/jina-embeddings-v2-base-code: the weights are baked in here.
ARG DENSE_MODEL=
ENV FASTEMBED_CACHE_PATH=/home/app/models MIRRORBASE_DENSE_MODEL=${DENSE_MODEL}
RUN if [ -n "$DENSE_MODEL" ]; then uv run --no-sync python -c "import sys; from fastembed import TextEmbedding; TextEmbedding(sys.argv[1])" "$DENSE_MODEL"; fi

ENV MIRRORBASE_DATA_DIR=/data MIRRORBASE_REPOS_FILE=/app/repos.yaml MCP_HOST=0.0.0.0 MCP_PORT=8080
EXPOSE 8080
CMD ["uv", "run", "--no-sync", "mirrorbase", "serve"]
