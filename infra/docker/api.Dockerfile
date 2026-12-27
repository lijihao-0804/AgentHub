FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
COPY --from=ghcr.io/astral-sh/uv:0.11.32@sha256:df4cae8f3a96d175e2e5f992e597550000edbe78fdc2594d5cd8de1a217f504c /uv /uvx /bin/

WORKDIR /app
COPY pyproject.toml uv.lock README.md alembic.ini ./
RUN uv sync --locked --no-dev --no-cache --no-install-project \
    && groupadd --gid 10001 agenthub \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin agenthub \
    && install -d -m 0750 -o agenthub -g agenthub /var/lib/agenthub/blobs /var/lib/agenthub/hf_cache /var/lib/agenthub/beat

COPY apps ./apps
COPY packages ./packages
COPY migrations ./migrations
COPY scripts/local_setup.py scripts/bootstrap_checkpoint.py scripts/serve_api.py ./scripts/
# Use the environment built above. The application account cannot edit the code or environment.
ENV UV_NO_SYNC=1 PYTHONDONTWRITEBYTECODE=1 HF_HOME=/var/lib/agenthub/hf_cache
USER 10001:10001
EXPOSE 8000
CMD ["uv", "run", "python", "-m", "scripts.serve_api", "--host", "0.0.0.0", "--port", "8000"]
