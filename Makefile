export PYTHONPATH := src
UV ?= uv
COMPOSE ?= docker compose
ENV_FILE := $(if $(wildcard .env),--env-file .env,)

.PHONY: install check test format run run-once health report candles backtest up down logs status docker-test

install:            ## зависимости строго по uv.lock
	$(UV) sync --frozen

check:              ## линтер, формат, типы
	$(UV) run ruff check .
	$(UV) run ruff format --check .
	$(UV) run mypy

test:
	$(UV) run pytest

format:
	$(UV) run ruff format .

run:                ## сбор локально, без Docker
	$(UV) run $(ENV_FILE) python -m arb_scanner run

run-once:
	$(UV) run $(ENV_FILE) python -m arb_scanner run --once

health:
	$(UV) run python -m arb_scanner health

report:             ## покрытие, пропуски, задержка за 24 часа
	$(UV) run python -m arb_scanner report

candles:            ## свечи за 90 дней для бэктеста
	$(UV) run python -m arb_scanner candles

backtest:           ## отчёт этапа 3 (расчёт и бэктест фандинга)
	$(UV) run python -m arb_scanner backtest

up:                 ## собрать образ и запустить в фоне
	$(COMPOSE) up -d --build

down:               ## остановить; том с базой остаётся
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f --tail=100 scanner bot

status:             ## свежесть данных в работающем контейнере
	$(COMPOSE) exec scanner python -m arb_scanner health

docker-test:        ## check и test внутри контейнера без сети
	$(COMPOSE) run --rm --build test
