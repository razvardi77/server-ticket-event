FROM python:3.10 AS builder

WORKDIR /usr/src/app

RUN python3 -m venv /venv
ENV PATH="/venv/bin:$PATH"

RUN pip install --upgrade pip

COPY . .
RUN pip install --no-cache-dir .


# The tests need Postgres, so they run when the container starts, not at build time:
#   docker compose --profile test run --rm tests
FROM python:3.10 AS test_runner
WORKDIR /tmp
COPY --from=builder /venv /venv
COPY --from=builder /usr/src/app/tests tests
COPY --from=builder /usr/src/app/requirements-test.txt .
ENV PATH=/venv/bin:$PATH

RUN pip install --no-cache-dir -r requirements-test.txt

CMD ["pytest", "-q", "tests"]


FROM python:3.10 AS service
WORKDIR /root/app/site-packages
COPY --from=builder /venv /venv
ENV PATH=/venv/bin:$PATH