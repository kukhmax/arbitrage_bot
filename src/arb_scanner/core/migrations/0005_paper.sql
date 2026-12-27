-- Этап 4: сигналы и виртуальные сделки. Время: мс UTC. Деньги и ставки: текст с Decimal.

-- Расчёт последнего цикла сбора. Переписывается целиком, бот только читает.
CREATE TABLE funding_signals (
    id    INTEGER PRIMARY KEY,
    level TEXT NOT NULL CHECK (level IN ('stable', 'now')),
    coin  TEXT NOT NULL,
    data  TEXT NOT NULL    -- paper.signals.Signal в JSON
);

CREATE TABLE paper_state (
    key   TEXT PRIMARY KEY,    -- slot_ms: последнее обработанное окно; signals_ms: время расчёта
    value TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE paper_trades (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    coin              TEXT    NOT NULL,
    short_venue       TEXT    NOT NULL,
    short_symbol      TEXT    NOT NULL,
    long_venue        TEXT    NOT NULL,
    long_symbol       TEXT    NOT NULL,
    -- pending: ждёт исполнения входа; closing: ждёт исполнения выхода
    state             TEXT    NOT NULL
                      CHECK (state IN ('pending', 'open', 'closing', 'closed', 'cancelled')),
    notional_usd      TEXT    NOT NULL,  -- на одну ногу
    leverage          TEXT    NOT NULL,
    maintenance_short TEXT    NOT NULL,
    maintenance_long  TEXT    NOT NULL,
    signal_slot_ms    INTEGER NOT NULL,  -- окно сбора, в котором появился сигнал
    signal_hour_ms    INTEGER NOT NULL,  -- последняя выплата, известная на тот момент
    signal_spread     TEXT    NOT NULL,  -- средний за окно, доля за час
    signal_spread_now TEXT,
    signal_hold_share TEXT    NOT NULL,
    cost_estimate     TEXT    NOT NULL,  -- доля номинала: по ней решали о входе и решают о выходе
    forecast_net_apr  TEXT    NOT NULL,  -- прогноз на момент сигнала, для сравнения с фактом
    entry_ms          INTEGER,
    exit_slot_ms      INTEGER,           -- окно, в котором принято решение о выходе
    exit_hour_ms      INTEGER,           -- повторный вход только после более поздней выплаты
    exit_ms           INTEGER,
    reason            TEXT,              -- причина выхода или отмены
    liquidated        TEXT    CHECK (liquidated IN ('short', 'long')),
    funding_complete  INTEGER NOT NULL DEFAULT 0
);

-- По одной позиции на монету. closing не считается: при переходе в другую пару новая уже ждёт.
CREATE UNIQUE INDEX paper_trades_one_per_coin ON paper_trades (coin)
    WHERE state IN ('pending', 'open');

-- Четыре исполнения на сделку. Итог = фандинг + pnl_usd − fee_usd − slippage_usd − penalty_usd.
CREATE TABLE paper_fills (
    trade_id       INTEGER NOT NULL REFERENCES paper_trades (id),
    leg            TEXT    NOT NULL CHECK (leg IN ('short', 'long')),
    action         TEXT    NOT NULL CHECK (action IN ('open', 'close')),
    slot_ms        INTEGER NOT NULL,
    observed_at_ms INTEGER NOT NULL,
    price          TEXT    NOT NULL,  -- mark за единицу биржи
    slippage       TEXT    NOT NULL,  -- доля от середины стакана
    fee_usd        TEXT    NOT NULL,
    slippage_usd   TEXT    NOT NULL,
    penalty_usd    TEXT    NOT NULL,  -- потерянная при ликвидации поддерживающая маржа
    pnl_usd        TEXT    NOT NULL,  -- результат цены ноги, на входе 0
    PRIMARY KEY (trade_id, leg, action)
) WITHOUT ROWID;

-- Фандинг по часам и ногам, по фактическим ставкам из funding_history.
CREATE TABLE paper_funding (
    trade_id   INTEGER NOT NULL REFERENCES paper_trades (id),
    hour_ms    INTEGER NOT NULL,
    leg        TEXT    NOT NULL CHECK (leg IN ('short', 'long')),
    rate_1h    TEXT    NOT NULL,  -- доля за час, плюс: платит лонг
    amount_usd TEXT    NOT NULL,  -- плюс: получили
    PRIMARY KEY (trade_id, hour_ms, leg)
) WITHOUT ROWID;
