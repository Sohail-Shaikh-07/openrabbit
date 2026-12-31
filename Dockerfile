# syntax=docker/dockerfile:1.7

# ---------- Stage 1: Web Platform SPA build ----------
FROM node:22-slim AS web-build

WORKDIR /web

COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY web/ ./
RUN npm run build \
 && test -f /web/dist/index.html

# ---------- Stage 2: Python wheel build ----------
FROM python:3.12-slim AS build

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    POETRY_VERSION=2.4.1 \
    POETRY_VIRTUALENVS_CREATE=false \
    POETRY_NO_INTERACTION=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl build-essential \
 && rm -rf /var/lib/apt/lists/*

RUN pip install "poetry==${POETRY_VERSION}"

WORKDIR /build

COPY pyproject.toml poetry.lock README.md ./
COPY src ./src

RUN poetry build --format wheel \
 && ls -la dist/

# ---------- Stage 3: Non-root production runtime ----------
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    OPENRABBIT_HOME=/workspace \
    OPENRABBIT_UI_DIST=/opt/openrabbit/web-dist

RUN useradd --create-home --uid 1000 openrabbit \
 && mkdir -p /workspace /opt/openrabbit/web-dist \
 && chown -R openrabbit:openrabbit /workspace /opt/openrabbit

COPY --from=build /build/dist/*.whl /tmp/
COPY --from=web-build --chown=openrabbit:openrabbit /web/dist /opt/openrabbit/web-dist

RUN pip install /tmp/openrabbit-*.whl \
 && rm /tmp/openrabbit-*.whl

USER openrabbit
WORKDIR /workspace

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD openrabbit --version || exit 1

ENTRYPOINT ["openrabbit"]
CMD ["--help"]
