# Базовый образ: официальный python (hub.docker.com/_/python), версия зафиксирована.
# uv ставится с PyPI (github.com/astral-sh/uv), зависимости берутся строго из uv.lock.

FROM python:3.15.3-slim AS deps
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy
RUN pip install --no-cache-dir uv==0.14.0
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

# Проверки внутри контейнера: docker compose run --rm test
FROM deps AS test
RUN uv sync --frozen
ENV PATH=/opt/venv/bin:$PATH PYTHONPATH=/app/src
COPY . .
CMD ["sh", "-c", "ruff check . && ruff format --check . && mypy && pytest -q"]

# Рабочий образ (цель по умолчанию): без инструментов сборки и не от root.
FROM python:3.15.3-slim AS runtime
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
RUN groupadd --system --gid 10001 arb \
    && useradd --system --uid 10001 --gid arb --no-create-home arb
WORKDIR /app
COPY --from=deps /opt/venv /opt/venv
COPY src ./src
COPY config.yaml ./
RUN mkdir data backups && chown arb:arb data backups
USER arb
ENTRYPOINT ["python", "-m", "arb_scanner"]
CMD ["run"]
