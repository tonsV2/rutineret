FROM ghcr.io/astral-sh/uv:latest AS uv

FROM python:3.13-alpine
COPY --from=uv /uv /uvx /bin/
RUN apk add --no-cache gcc musl-dev linux-headers libffi-dev openssl-dev curl
WORKDIR /app

RUN addgroup -g 1000 -S appgroup && \
    adduser -u 1000 -S appuser -G appgroup -s /sbin/nologin

COPY --chown=root:root pyproject.toml uv.lock ./
# The locked versions, not a fresh resolution (--locked fails the build when uv.lock is out of date): the code runs from /app via PYTHONPATH, so only the dependencies are installed
RUN uv export --locked --no-dev --no-emit-project --no-hashes -o /tmp/requirements.txt && \
    uv pip install --system -r /tmp/requirements.txt && \
    rm /tmp/requirements.txt

COPY --chown=root:root . .
ENV PYTHONPATH=/app
USER appuser
