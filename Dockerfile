# Layers are ordered so a code change only re-runs the cheap steps: the pinned
# dependencies (requirements.lock) are installed before any source is copied.

FROM python:3.10 AS builder

WORKDIR /usr/src/app

RUN python3 -m venv /venv
ENV PATH="/venv/bin:$PATH"

RUN pip install --upgrade pip

# Dependencies: rebuilt only when requirements.lock changes. The cache mount
# keeps downloaded wheels between builds, even when this layer is rebuilt.
COPY requirements.lock .
RUN --mount=type=cache,target=/root/.cache/pip pip install -r requirements.lock

# The app itself (the Alembic migrations ship inside the package).
# --no-deps: everything is already installed from the lock;
# --no-build-isolation: build with the pinned setuptools/wheel, no download.
COPY setup.cfg pyproject.toml README.md ./
COPY src/ src/
RUN pip install --no-cache-dir --no-deps --no-build-isolation . \
    && pip check


# Test-only packages, kept out of the app's venv and cached on their own.
FROM python:3.10 AS test_deps
COPY requirements-test.txt .
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --target /test-deps -r requirements-test.txt


# The tests need Postgres, so they run when the container starts, not at build time:
#   docker compose --profile test run --rm tests
FROM python:3.10 AS test_runner
WORKDIR /tmp
COPY --from=builder /venv /venv
COPY --from=test_deps /test-deps /test-deps
ENV PATH=/venv/bin:$PATH \
    PYTHONPATH=/test-deps
COPY tests tests
CMD ["python", "-m", "pytest", "-q", "tests"]


FROM python:3.10 AS service
WORKDIR /root/app/site-packages
COPY --from=builder /venv /venv
ENV PATH=/venv/bin:$PATH
