"""Конфиг из config.yaml. Неизвестные ключи запрещены: опечатка не должна пройти молча."""

from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    PositiveFloat,
    PositiveInt,
)

Positive = Annotated[Decimal, Field(gt=0)]
Share = Annotated[Decimal, Field(ge=0, le=1)]

# Значения этих переменных вырезаются из журнала.
SECRET_ENV_VARS = ("TELEGRAM_BOT_TOKEN", "JUPITER_API_KEY")


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CollectionSettings(Section):
    interval_s: PositiveInt
    job_timeout_s: PositiveFloat
    raw_retention_days: PositiveInt
    history_days: PositiveInt
    history_deadline_s: PositiveFloat
    history_timeout_s: PositiveFloat
    book_concurrency: PositiveInt
    extended_rfq_books: bool


class HttpSettings(Section):
    user_agent: str
    max_attempts: PositiveInt
    backoff_base_s: PositiveFloat
    backoff_max_s: PositiveFloat
    max_retry_after_s: PositiveFloat


class Limit(Section):
    capacity: PositiveInt
    period_s: PositiveFloat


class SourceSettings(Section):
    base_url: HttpUrl
    limit: Limit
    timeout_s: PositiveFloat = 10.0
    stale_after_s: PositiveFloat = 600.0


class Fees(Section):
    taker: Share
    maker: Share


class FundingThresholds(Section):
    hot_net_apr: Positive
    stable_net_apr_7d: Positive
    stable_min_hold_share: Share
    exit_net_apr: Positive
    exit_net_apr_stable: Positive
    max_leverage: Positive
    min_liq_distance: Share
    max_slippage_per_fill: Share
    switch_min_gain_apr: Positive
    notional_sizes_usd: list[Positive]
    max_price_mismatch: Share
    unblocked_coins: list[str]
    ticker_aliases: dict[str, str]
    horizon_h: PositiveInt  # на какой срок считается net_apr в сигналах
    stable_window_h: PositiveInt


class BacktestSettings(Section):
    validation_days: PositiveInt  # последние дни истории, на которых пороги не подбираются
    min_trades: PositiveInt  # меньше сделок: вывод «данных мало»
    grid_window_h: list[PositiveInt]
    grid_entry_net_apr: list[Positive]
    cost_multipliers: list[Positive]
    delays_min: list[PositiveInt]


class PtCarryThresholds(Section):
    max_leverage: Positive
    min_hf: Positive
    min_net_edge_over_unlevered: Share
    min_pool_liquidity_usd: Positive
    days_to_expiry: tuple[PositiveInt, PositiveInt]
    interval_min: PositiveInt
    max_age_min: PositiveInt
    watch_liquidity_usd: Positive
    free_borrow_multiple: Positive
    gas_units_per_side: PositiveInt
    gas_usd_other_chains: Positive
    yield_shocks: tuple[Share, ...]
    borrow_multiplier: Positive
    depegs: tuple[Share, ...]
    reentry_h: PositiveInt


class LstThresholds(Section):
    min_net: Share
    zscore_30d: Positive
    max_time_skew_s: PositiveInt
    max_age_min: PositiveInt
    zscore_window_days: PositiveInt
    zscore_min_days: PositiveInt
    stress_wait_multiplier: Positive
    gas_units_wsteth: PositiveInt
    gas_units_reth: PositiveInt
    gas_sol: Positive
    marinade_buffer_h: PositiveInt
    funding_window_h: PositiveInt
    reentry_h: PositiveInt


class FinalSettings(Section):
    since: AwareDatetime  # начало замера виртуальной торговли
    min_days: PositiveInt
    min_trades: PositiveInt
    server_usd_month: Annotated[Decimal, Field(ge=0)]
    api_usd_month: Annotated[Decimal, Field(ge=0)]
    capitals_usd: list[Positive]


class AlertSettings(Section):
    cooldown_hours: Positive
    resend_if_change: Share
    hot_digest_min: Annotated[int, Field(ge=0)]  # 0: быстрые сигналы не присылать
    low_volume_usd: Positive  # суточный объём меньше: пометка в рисках
    stale_after_min: PositiveInt
    check_every_s: PositiveInt
    # Строкой, а не временем: YAML без кавычек превращает 10:00 в число 600.
    daily_summary_time: Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]
    mute_default_hours: PositiveInt


class BackupSettings(Section):
    # Строкой: YAML без кавычек превращает 04:20 в число.
    time: Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]
    keep: PositiveInt
    dir: Path
    stale_after_h: PositiveInt


class Config(Section):
    database_path: Path
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"]
    paper_size_usd: Positive
    collection: CollectionSettings
    http: HttpSettings
    sources: dict[str, SourceSettings]
    fees: dict[str, Fees]
    funding: FundingThresholds
    backtest: BacktestSettings
    pt_carry: PtCarryThresholds
    lst: LstThresholds
    final: FinalSettings
    alerts: AlertSettings
    backup: BackupSettings


def load_config(path: Path) -> Config:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        raise ValueError(f"YAML не разобран: {error}") from error
    return Config.model_validate(data)


def secret_values(environ: Mapping[str, str]) -> list[str]:
    return [value for name in SECRET_ENV_VARS if (value := environ.get(name))]
