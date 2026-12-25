"""Конфиг, время, журнал, командная строка."""

import logging
import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from arb_scanner.__main__ import main
from arb_scanner.core.clock import format_warsaw, from_ms, to_ms
from arb_scanner.core.config import Config, load_config, secret_values
from arb_scanner.core.log import RedactingFormatter
from arb_scanner.core.runner import Job

CONFIG = Path(__file__).resolve().parent.parent / "config.yaml"


@pytest.fixture
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


def test_repository_config_matches_the_task() -> None:
    config = load_config(CONFIG)
    assert config.paper_size_usd == Decimal("1000")
    assert config.funding.hot_net_apr == Decimal("0.30")
    assert config.funding.max_slippage_per_fill == Decimal("0.001")
    assert config.fees["hyperliquid"].taker == Decimal("0.00045")
    assert config.fees["extended"].taker == Decimal("0.00035")
    assert config.pt_carry.days_to_expiry == (14, 180)
    assert config.lst.min_net == Decimal("0.005")
    assert config.alerts.cooldown_hours == Decimal("4")


def test_typo_in_config_is_an_error(tmp_path: Path) -> None:
    data = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    data["funding"]["hot_net_arp"] = 1
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ValueError, match="hot_net_arp"):
        load_config(path)


@pytest.mark.parametrize("content", ["a: [", "", "- 1"])
def test_broken_config_gives_exit_code_2(tmp_path: Path, content: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(content, encoding="utf-8")
    assert main(["--config", str(path), "check-config"]) == 2


@pytest.mark.usefixtures("restore_logging")
def test_commands_work_on_an_empty_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def no_jobs(config: Config, connection: sqlite3.Connection) -> AsyncIterator[list[Job]]:
        yield []

    monkeypatch.setattr("arb_scanner.__main__.open_jobs", no_jobs)
    data = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    data["database_path"] = str(tmp_path / "arb.db")
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    for command in (["migrate"], ["run", "--once"], ["health"], ["report"]):
        assert main(["--config", str(path), *command]) == 0
    output = capsys.readouterr().out
    assert "данных нет" in output and "Данных пока нет" in output


def test_time_round_trip_and_warsaw() -> None:
    moment = datetime(2026, 12, 25, 16, 30, 0, 123000, tzinfo=UTC)
    assert from_ms(to_ms(moment)) == moment
    assert format_warsaw(moment) == "25.12.2026 17:30 CET"
    assert format_warsaw(datetime(2026, 7, 1, 10, tzinfo=UTC)) == "01.07.2026 12:00 CEST"
    with pytest.raises(ValueError):
        to_ms(datetime(2026, 12, 25))


def test_secrets_are_removed_from_log() -> None:
    secrets = secret_values({"TELEGRAM_BOT_TOKEN": "123:SECRET", "JUPITER_API_KEY": ""})
    record = logging.LogRecord("x", logging.INFO, "f", 1, "url /bot%s/send", ("123:SECRET",), None)
    text = RedactingFormatter(secrets).format(record)
    assert "SECRET" not in text and "***" in text
