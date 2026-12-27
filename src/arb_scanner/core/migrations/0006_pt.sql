-- Этап 6: модуль B. Время: мс UTC. Ставки и деньги: текст с Decimal. NULL это нет данных.

CREATE TABLE pt_state (
    key   TEXT PRIMARY KEY,   -- когда источник опрошен в последний раз: pendle_ms и т. п.
    value TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE pt_markets (
    chain_id       INTEGER NOT NULL,
    market         TEXT    NOT NULL,
    observed_at_ms INTEGER NOT NULL,
    name           TEXT    NOT NULL,
    pt             TEXT    NOT NULL,
    accounting     TEXT    NOT NULL,  -- в этом активе PT гасится один к одному
    expiry_ms      INTEGER NOT NULL,
    implied_apy    TEXT,
    underlying_apy TEXT,
    liquidity_usd  TEXT,
    PRIMARY KEY (chain_id, market, observed_at_ms)
) WITHOUT ROWID;

-- Под какой PT и в чём можно занять, со ставками на этот момент.
CREATE TABLE pt_loans (
    chain_id       INTEGER NOT NULL,
    pt             TEXT    NOT NULL,
    protocol       TEXT    NOT NULL,  -- morpho | aave
    option         TEXT    NOT NULL,  -- Morpho: id рынка; Aave: пул и токен долга через «:»
    observed_at_ms INTEGER NOT NULL,
    debt_token     TEXT    NOT NULL,
    debt_symbol    TEXT,
    lltv           TEXT    NOT NULL,
    borrow_now     TEXT,
    borrow_7d      TEXT,
    borrow_max_30d TEXT,
    free_usd       TEXT,
    supply_capped  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chain_id, pt, protocol, option, observed_at_ms)
) WITHOUT ROWID;

-- Тип оракула из каталога Pendle.
CREATE TABLE pt_oracles (
    chain_id          INTEGER NOT NULL,
    pt                TEXT    NOT NULL,
    protocol          TEXT    NOT NULL,
    debt_token        TEXT    NOT NULL,
    oracle_pt         TEXT,
    oracle_underlying TEXT,
    observed_at_ms    INTEGER NOT NULL,
    PRIMARY KEY (chain_id, pt, protocol, debt_token)
) WITHOUT ROWID;

CREATE TABLE pt_tokens (
    chain_id INTEGER NOT NULL,
    token    TEXT    NOT NULL,
    symbol   TEXT,
    decimals INTEGER NOT NULL,
    PRIMARY KEY (chain_id, token)
) WITHOUT ROWID;

-- Цена токена в USD (Pendle).
CREATE TABLE pt_prices (
    chain_id       INTEGER NOT NULL,
    token          TEXT    NOT NULL,
    observed_at_ms INTEGER NOT NULL,
    price_usd      TEXT    NOT NULL,
    PRIMARY KEY (chain_id, token, observed_at_ms)
) WITHOUT ROWID;

-- Исполнимость: комиссия и спред в одну сторону и стакан (пул и лимитные заявки).
CREATE TABLE pt_quotes (
    chain_id       INTEGER NOT NULL,
    market         TEXT    NOT NULL,
    observed_at_ms INTEGER NOT NULL,
    side_cost      TEXT,
    buy            TEXT,  -- JSON: [[доходность, PT в пуле, PT в заявках], …]
    sell           TEXT,
    PRIMARY KEY (chain_id, market, observed_at_ms)
) WITHOUT ROWID;

-- Отдельные числа: usdc_supply_apy, gas_price_wei.
CREATE TABLE pt_rates (
    name           TEXT    NOT NULL,
    observed_at_ms INTEGER NOT NULL,
    value          TEXT    NOT NULL,
    PRIMARY KEY (name, observed_at_ms)
) WITHOUT ROWID;

-- История по суткам: максимум ставки за 30 дней и разбор «как часто».
CREATE TABLE pt_borrow_days (
    chain_id       INTEGER NOT NULL,
    protocol       TEXT    NOT NULL,
    option         TEXT    NOT NULL,
    day_ms         INTEGER NOT NULL,
    borrow_apy     TEXT    NOT NULL,
    observed_at_ms INTEGER NOT NULL,
    PRIMARY KEY (chain_id, protocol, option, day_ms)
) WITHOUT ROWID;

CREATE TABLE pt_yield_days (
    chain_id       INTEGER NOT NULL,
    market         TEXT    NOT NULL,
    day_ms         INTEGER NOT NULL,
    implied_apy    TEXT    NOT NULL,
    observed_at_ms INTEGER NOT NULL,
    PRIMARY KEY (chain_id, market, day_ms)
) WITHOUT ROWID;

-- Расчёт последнего цикла. Переписывается целиком, бот только читает.
CREATE TABLE pt_assessments (
    key  TEXT PRIMARY KEY,
    data TEXT NOT NULL    -- strategies.pt_carry.Assessment в JSON
) WITHOUT ROWID;

CREATE TABLE pt_trades (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    chain_id           INTEGER NOT NULL,
    market             TEXT    NOT NULL,
    protocol           TEXT    NOT NULL,
    option             TEXT    NOT NULL,
    pt                 TEXT    NOT NULL,
    name               TEXT    NOT NULL,
    accounting         TEXT    NOT NULL,
    debt_token         TEXT    NOT NULL,
    debt_symbol        TEXT    NOT NULL,
    expiry_ms          INTEGER NOT NULL,
    state              TEXT    NOT NULL
                       CHECK (state IN ('pending', 'open', 'closed', 'cancelled')),
    capital_usd        TEXT    NOT NULL,
    leverage           TEXT    NOT NULL,
    lltv               TEXT    NOT NULL,
    signal_ms          INTEGER NOT NULL,  -- расчёт, на котором появился сигнал
    forecast_net_apr   TEXT    NOT NULL,  -- для сравнения с фактом на этапе 8
    forecast_unlevered TEXT    NOT NULL,
    entry_ms           INTEGER,
    entry_implied_apy  TEXT,
    pt_amount          TEXT,              -- при погашении это столько же расчётного актива
    entry_asset_usd    TEXT,
    debt_tokens        TEXT,              -- занято, без процентов
    entry_debt_usd     TEXT,
    gas_usd            TEXT,              -- за все сделанные транзакции
    exit_ms            INTEGER,
    exit_pt_price      TEXT,              -- в расчётном активе, с издержками; 1 при погашении
    exit_asset_usd     TEXT,
    exit_debt_usd      TEXT,
    proceeds_usd       TEXT,
    repaid_usd         TEXT,
    pnl_usd            TEXT,              -- proceeds − repaid − capital − gas
    reason             TEXT               -- причина выхода или отмены
);

CREATE UNIQUE INDEX pt_trades_one_per_market ON pt_trades (chain_id, market)
    WHERE state IN ('pending', 'open');

-- Переоценка открытой сделки на каждом новом наблюдении.
CREATE TABLE pt_marks (
    trade_id        INTEGER NOT NULL REFERENCES pt_trades (id),
    observed_at_ms  INTEGER NOT NULL,
    implied_apy     TEXT,
    borrow_apy      TEXT,   -- по ней начислены проценты за отрезок до этой отметки
    interest_tokens TEXT    NOT NULL,
    value_usd       TEXT,
    debt_usd        TEXT,
    hf              TEXT,
    PRIMARY KEY (trade_id, observed_at_ms)
) WITHOUT ROWID;
