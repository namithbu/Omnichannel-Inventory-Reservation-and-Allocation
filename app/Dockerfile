# syntax=docker/dockerfile:1
# Three stages from one file:
#   deps    - Python + runtime dependencies + non-root user (shared base, no application code)
#   runtime - deps + application code (used by app1, app2 and the one-shot migrate service)
#   test    - deps + test dependencies + application code + tests (`docker compose run --rm tests`)
#
# Both final stages build on `deps`, not on each other, so editing application code never re-runs a
# pip install: dependency layers stay cached and builds do not depend on PyPI being reachable.

FROM python:3.13-slim AS deps

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=60 \
    PIP_RETRIES=10

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# Never run as root inside the container.
RUN useradd --create-home --uid 10001 appuser


FROM deps AS runtime

COPY inventory ./inventory
USER appuser
EXPOSE 8000

# Exec form: uvicorn is PID 1 and receives SIGTERM directly for a graceful shutdown.
# --timeout-keep-alive 75 > nginx's upstream keepalive_timeout (60 s): the proxy always closes an idle
# connection first. With uvicorn's default (5 s) nginx sometimes sent a request on a connection uvicorn was
# closing and returned 502 (found by the Phase 9 load run).
# --no-access-log: nginx already logs every request (with $request_id, status and timings); a second access
# line per request from uvicorn cost CPU on the hot path and added nothing.
# Worker processes per container: WEB_CONCURRENCY (read by uvicorn itself; compose default 2, see README).
CMD ["uvicorn", "--factory", "inventory.main:create_app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "10", "--timeout-keep-alive", "75", "--no-access-log"]


FROM deps AS test

COPY requirements-dev.txt .
RUN pip install -r requirements-dev.txt
COPY pyproject.toml .
COPY inventory ./inventory
COPY tests ./tests
USER appuser
# /app is read-only for appuser; pytest's cache and Hypothesis' example database are local-dev
# conveniences, so they are disabled here.
ENV PYTEST_ADDOPTS="-p no:cacheprovider" \
    HYPOTHESIS_PROFILE=ci

CMD ["pytest"]
