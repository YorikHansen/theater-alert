FROM python:3.14-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
RUN pip install uv

# Dependencies only — cached unless pyproject.toml/uv.lock change.
COPY pyproject.toml uv.lock ./
RUN uv sync --no-dev --no-install-project --frozen

# Browser install — cached unless the Playwright (dependency) version changes.
RUN uv run --no-sync playwright install --with-deps chromium

# Source last — code changes don't bust the layers above.
COPY src ./src
RUN uv sync --no-dev --frozen

EXPOSE 8080

CMD ["uv", "run", "theater-alert", "run"]
