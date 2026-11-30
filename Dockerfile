FROM python:3.14-slim@sha256:a2b82f3c48559aa0a8446d9af49826b6e2b2016f4cd2afabfe6013ec53729170 AS base
WORKDIR /app
# Skip writing .pyc files: this app's runtime root filesystem is read-only
# in production (see osa-deploy's osa-backend Quadlets), and there's
# nothing to gain from bytecode-caching an image whose interpreter starts
# fresh on every deploy anyway. Also avoids a doomed write attempt every
# time docker-entrypoint.sh's `alembic upgrade head` freshly imports
# alembic/versions/*.py on container start.
ENV PYTHONDONTWRITEBYTECODE=1
# postgresql-client-18: pg_dump/pg_restore/psql, used by
# app/services/backup_service.py and scripts/backup_db.py/restore_db.py.
# Shared by dev and prod (both need to run backups/restores). Pinned via
# the official PGDG repo instead of Debian's bundled version (Debian
# trixie only ships v17) -- pg_dump/pg_restore/psql must be >= the
# Postgres server's major version to safely dump from and restore into it
# across a major-version upgrade.
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates gnupg postgresql-common \
    && sh /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y \
    && apt-get install -y --no-install-recommends postgresql-client-18 \
    && apt-get purge -y --auto-remove curl gnupg \
    && rm -rf /var/lib/apt/lists/*

FROM python:3.14-slim@sha256:a2b82f3c48559aa0a8446d9af49826b6e2b2016f4cd2afabfe6013ec53729170 AS builder
WORKDIR /build
COPY requirements.lock .
# --require-hashes: every pin in the lock carries the hashes of its release
# files, so a re-uploaded release or a poisoned mirror cannot replace code
# that ends up in the production image.
RUN pip install --no-cache-dir --require-hashes --prefix=/install -r requirements.lock

FROM base AS dev
# libatomic1: required by pyright's bundled prebuilt Node.js runtime, which
# is missing from the python:3.14-slim base image.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/*
# Installs from the lock file, not requirements-dev.txt directly -- the
# same pinned versions CI installs via `uv pip install --system
# --require-hashes -r requirements-dev.lock`, so a routine image rebuild can
# never silently pick up a newer ruff/pyright/pytest from PyPI than what
# pre-commit and CI are actually gated on. requirements-dev.lock already
# transitively includes requirements.txt's runtime pins, so no separate
# requirements.txt copy is needed here.
COPY requirements-dev.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements-dev.lock
# The dev container bind-mounts the source tree onto /app, which is also its
# working directory. Without its own HOME, every tool run inside it (pip,
# pip-audit, pyright, uv) writes its caches into the source tree (.cache/,
# .local/), and .local/lib/pythonX.Y/site-packages is then imported as the
# user site -- shadowing the lock-pinned packages installed above with
# whatever a past `pip install --user` left behind. /tmp lives in the
# container's own writable layer and disappears with the container.
ENV HOME=/tmp
# --reload-dir app: watch only the application package, not the whole mounted
# tree (.git, caches, tests, coverage output), which is orders of magnitude
# larger and never needs a reload. main.py sits outside it and changes rarely;
# restart the container after editing it.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--reload", "--reload-dir", "app"]

FROM base AS prod
RUN groupadd --gid 1000 app && useradd --uid 1000 --gid app --no-create-home app
COPY --from=builder /install /usr/local
COPY --chown=app:app . .
RUN chmod +x docker-entrypoint.sh
USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8000/')"]
ENTRYPOINT ["./docker-entrypoint.sh"]
# 1 worker: no cron/background-job coordination concern drives this
# choice anymore (cron jobs and ad-hoc background jobs both run
# exclusively in the dedicated osa-backend-worker container now, see
# app/worker/settings.py) -- raising this is a plain, independent
# capacity decision for the web process itself.
# --graceful-timeout matches --timeout above deliberately: a request can
# never legitimately run longer than --timeout (120s) without gunicorn
# already killing that worker as hung during normal operation, so a
# shutdown's grace period doesn't need to allow any more than that same
# ceiling (see osa-deploy's osa-backend Quadlet StopTimeout=/TimeoutStopSec=,
# which are sized off this same value plus a buffer).
# --forwarded-allow-ips: the only client of the published port is Caddy, which
# overwrites any X-Forwarded-For sent by a visitor, so the header is trusted
# from every peer address. Without it request.client.host is the same
# internal address for every visitor and all per-address rate limits and the
# login lockout collapse into one shared bucket (see app/core/rate_limit.py).
CMD ["gunicorn", "main:app", "--worker-class", "uvicorn.workers.UvicornWorker", \
     "--bind", "0.0.0.0:8000", "--workers", "1", "--timeout", "120", \
     "--graceful-timeout", "120", "--forwarded-allow-ips", "*", \
     "--access-logfile", "-", "--no-control-socket"]
# --no-control-socket: this feature (gunicorn >= 25.1.0) is for gunicornc,
# a CLI tool for runtime worker management -- unused here (Podman/systemd
# own the container lifecycle instead). Without this flag, gunicorn tries
# to create $HOME/.gunicorn/gunicorn.ctl by default, which fails with a
# permission error on every start: the app user above is created with
# --no-create-home, so its $HOME (/home/app) was never actually created.
