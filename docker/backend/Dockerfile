FROM python:3.13-slim-trixie

WORKDIR /app

# Unbuffered stdout/stderr — otherwise Python block-buffers print()/log output
# to the Docker pipe (~8KB) and lifespan output (notably the first-time setup
# token in main.py) never reaches `docker logs`. Matches docker/scheduler/Dockerfile.
ENV PYTHONUNBUFFERED=1

# Install curl for healthcheck, git for GitHub cloning, libmagic for file type detection
#
# `tzdata-legacy` carries the IANA *backward-compatibility links* (#1823). Debian
# 13 "trixie" split them out of `tzdata`, and this image was `FROM python:3.13-slim`
# with no codename pin — so it silently migrated bookworm→trixie and lost
# `/usr/share/zoneinfo/Europe/Kiev` (and every other legacy alias) without anyone
# changing a line. The codename is now pinned (#3079), so the next Debian release
# is a reviewed diff here rather than a rebuild side effect. `zoneinfo.ZoneInfo("Europe/Kiev")` then raises
# ZoneInfoNotFoundError inside APScheduler's `astimezone()`, which is how a
# perfectly ordinary schedule create started 500ing. Do NOT drop this when
# slimming the image — `tests/unit/test_1823_tz_capability_parity.py` fails if
# an image that resolves timezones declares no tz-data source.
# `postgresql-client-17` (#2216) carries pg_dump for the nightly PostgreSQL
# backup arm (services/db_backup_service.py). MAJOR-PINNED deliberately, not
# the floating `postgresql-client` meta-package: this image already migrated
# bookworm→trixie silently once (#1823, the tzdata split above), and an
# unpinned client's major could change under an unrelated rebuild — breaking
# every PG install's backups at once. pg_dump handles servers ≤ its own major
# (bundled dev PG is 16); a future server-major above 17 fails LOUDLY
# (non-zero exit → operator alarm), never silently.
RUN apt-get update && apt-get install -y --no-install-recommends curl git libmagic1 ffmpeg tzdata-legacy postgresql-client-17 && rm -rf /var/lib/apt/lists/*

# Build-time provenance (#926). Each arg is forwarded by docker-compose
# `backend.build.args` from shell vars set by `scripts/deploy/start.sh`.
# Re-exported as ENV so the running container reads them via os.getenv()
# and `GET /api/version` can return commit/branch/build-date for the
# image actually in flight. Defaults to "unknown" so local builds and
# operators who skip start.sh still get a well-typed response.
ARG VERSION=unknown
ARG GIT_COMMIT=unknown
ARG GIT_COMMIT_SUBJECT=unknown
ARG GIT_COMMIT_TIMESTAMP=unknown
ARG GIT_BRANCH=unknown
ARG BUILD_DATE=unknown
ENV VERSION=${VERSION} \
    GIT_COMMIT=${GIT_COMMIT} \
    GIT_COMMIT_SUBJECT=${GIT_COMMIT_SUBJECT} \
    GIT_COMMIT_TIMESTAMP=${GIT_COMMIT_TIMESTAMP} \
    GIT_BRANCH=${GIT_BRANCH} \
    BUILD_DATE=${BUILD_DATE}

# Python runtime dependencies: exact pins in src/backend/requirements.txt,
# where Dependabot reads them (trinity-enterprise#1124). Comments on why each
# pin is what it is live next to the pin in that file.
COPY ../../src/backend/requirements.txt /opt/trinity/backend-requirements.txt
RUN pip install --no-cache-dir -r /opt/trinity/backend-requirements.txt

# Copy all top-level backend modules. Globbed (not enumerated) so a new
# top-level module can never be silently dropped from the prod image again
# (#1033: redis_breaker_util.py was added but never added to the explicit
# COPY list, crash-looping the backend on boot). Subdirectories are copied
# wholesale below.
COPY ../../src/backend/*.py /app/

# Copy module directories
COPY ../../src/backend/routers /app/routers/
COPY ../../src/backend/services /app/services/
COPY ../../src/backend/adapters /app/adapters/
COPY ../../src/backend/utils /app/utils/
COPY ../../src/backend/db /app/db/
COPY ../../src/backend/canary /app/canary/
# Workspace / client portal (ent#356). A new top-level backend package must be
# listed here or the image builds fine and the app dies at import — `main.py`
# does `from client_portal.router import ...` and the container has no such
# module (#1033's class). `prod-image-smoke` is what catches it; source-only CI
# cannot, because the source tree always has the directory.
COPY ../../src/backend/client_portal /app/client_portal/
# Multi-agent rooms (ent#443) — same rule, one module later. `main.py` imports
# `shared_sessions.router` unconditionally now, so an image without this package
# builds clean and dies at import with ModuleNotFoundError. That is exactly what
# `prod-image-smoke` caught on the PR that added it.
COPY ../../src/backend/shared_sessions /app/shared_sessions/

# Alembic migration scripts (#1183). db/alembic_runner.py points Alembic's
# script_location at /app/migrations at runtime, so the directory MUST ship in
# the image — the COPY *.py glob above only catches top-level modules, not this
# subdir (same #1033 packaging-gap class). Without it, a PostgreSQL deploy
# crash-loops in init_database() -> upgrade_to_head() (no script directory).
# alembic.ini is for CLI/autogenerate use (the runner builds its Config
# programmatically); copied so `alembic` works inside the container for ops.
COPY ../../src/backend/migrations /app/migrations/
COPY ../../src/backend/alembic.ini /app/alembic.ini

# Copy configuration files (documentation, templates)
COPY ../../config/process-docs /app/config/process-docs/
COPY ../../config/process-templates /app/config/process-templates/
# Bundled system manifests — the default first-run starter fleet lives here
# (trinity-enterprise#124). Dev compose bind-mounts ./config/manifests over
# this (the ./src/backend:/app mount shadows image COPYs); prod relies on it.
COPY ../../config/manifests /app/config/manifests/

# Platform version file — read by /api/version (#958). The dev compose also
# bind-mounts ./VERSION:/app/VERSION:ro for hot edits, but prod compose
# doesn't, so without this COPY the version field falls back to "unknown".
COPY ../../VERSION /app/VERSION

# trinity-enterprise#1022: bake the retrieval-memory embedding model into the
# image, OUTSIDE /app (the dev compose bind-mounts ./src/backend over /app, which
# would shadow it), and verify the ONNX file's sha256 so the build cannot pick
# up a silently changed upload. At runtime HF_HUB_OFFLINE=1 + local_files_only
# mean nothing is ever downloaded; ~235 MB on disk, loaded lazily per worker,
# and only when the platform switch (trinity_memory_enabled) is on.
ENV FASTEMBED_CACHE_PATH=/opt/trinity/models \
    HF_HUB_DISABLE_TELEMETRY=1
RUN mkdir -p /opt/trinity/models && \
    python -c "from fastembed import TextEmbedding; TextEmbedding('sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2', cache_dir='/opt/trinity/models')" && \
    f="$(find /opt/trinity/models -name model_optimized.onnx | head -1)" && \
    actual="$(sha256sum "$f" | cut -d' ' -f1)" && \
    test "$actual" = "634d0f66c29dc934c8fa72b8a4fe91dd4d420a22f1d82a241058d4316e659a99" || { echo "embedding model sha256 mismatch: $actual"; exit 1; } && \
    chown -R 1000:1000 /opt/trinity/models
ENV HF_HUB_OFFLINE=1

# #4175: refuse SQLite inside the image; db/engine.py reads this.
ENV TRINITY_REQUIRE_POSTGRES=1

# Ensure all files are readable
RUN chmod -R 644 /app/*.py /app/alembic.ini && \
    chmod -R 755 /app/routers /app/services /app/adapters /app/utils /app/db /app/canary /app/migrations && \
    find /app/routers /app/services /app/adapters /app/utils /app/db /app/canary /app/migrations -name "*.py" -exec chmod 644 {} \;

# Run as non-root (CSO hardening, issue #874). UID 1000 must match scheduler
# because both services share /data (SQLite trinity.db). /agent-configs is
# included because services/agent_service/deploy.py writes templates there;
# a root-owned mount point would trigger the silent ./config/agent-templates
# fallback and templates would vanish on restart.
RUN groupadd --gid 1000 trinity && \
    useradd --uid 1000 --gid trinity --home-dir /app --shell /bin/bash trinity && \
    mkdir -p /data /agent-configs && \
    chown -R trinity:trinity /app /data /agent-configs

USER trinity

EXPOSE 8000

# --no-proxy-headers (trinity-enterprise#873): uvicorn must never rewrite the
# client address. The former `--forwarded-allow-ips=*` let ANY caller choose its
# own address on a bare `docker run`; utils/client_ip.py now resolves it from
# explicitly configured proxies only, and trusts none by default.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--no-server-header", "--no-proxy-headers"]

