-- Данные модуля A. Время: миллисекунды UTC. Деньги и ставки: текст с Decimal.
-- slot_ms: начало пятиминутного окна. Ключ с ним не даёт повторному запуску создать дубли.

CREATE TABLE markets (
    venue              TEXT    NOT NULL,
    symbol             TEXT    NOT NULL,  -- имя рынка на бирже
    venue_ref          TEXT    NOT NULL,  -- чем запрашивать: market_id у Lighter, иначе symbol
    coin               TEXT    NOT NULL,  -- общий тикер
    multiplier         INTEGER NOT NULL,  -- монет в одной единице цены (kPEPE: 1000)
    rfq                INTEGER NOT NULL CHECK (rfq IN (0, 1)),
    maintenance_margin TEXT,              -- поддерживающая маржа, доля
    book_since_ms      INTEGER,           -- с какого слота нужен стакан, NULL: не нужен
    first_seen_ms      INTEGER NOT NULL,  -- слот первого наблюдения
    last_seen_ms       INTEGER NOT NULL,  -- слот последнего наблюдения
    PRIMARY KEY (venue, symbol)
);

CREATE TABLE perp_snapshots (
    venue             TEXT    NOT NULL,
    symbol            TEXT    NOT NULL,
    slot_ms           INTEGER NOT NULL,
    observed_at_ms    INTEGER NOT NULL,  -- когда получен ответ биржи
    funding_1h        TEXT,              -- доля за час, плюс: платит лонг
    mark_px           TEXT,              -- за единицу биржи, не за монету
    index_px          TEXT,
    open_interest_usd TEXT,              -- одна сторона
    volume_24h_usd    TEXT,
    PRIMARY KEY (venue, symbol, slot_ms)
) WITHOUT ROWID;

CREATE INDEX perp_snapshots_slot ON perp_snapshots (slot_ms);

CREATE TABLE book_snapshots (
    venue          TEXT    NOT NULL,
    symbol         TEXT    NOT NULL,
    slot_ms        INTEGER NOT NULL,
    observed_at_ms INTEGER NOT NULL,
    best_bid       TEXT,
    best_ask       TEXT,
    slippage       TEXT    NOT NULL,  -- {"1000": {"buy": "0.0001", "sell": null}}
    PRIMARY KEY (venue, symbol, slot_ms)
) WITHOUT ROWID;

CREATE INDEX book_snapshots_slot ON book_snapshots (slot_ms);

CREATE TABLE funding_history (
    venue         TEXT    NOT NULL,
    symbol        TEXT    NOT NULL,
    hour_ms       INTEGER NOT NULL,  -- час выплаты
    time_ms       INTEGER NOT NULL,  -- метка биржи как есть
    rate_1h       TEXT    NOT NULL,  -- доля за час, плюс: платит лонг
    fetched_at_ms INTEGER NOT NULL,
    PRIMARY KEY (venue, symbol, hour_ms)
) WITHOUT ROWID;

CREATE TABLE history_state (
    venue           TEXT    NOT NULL,
    symbol          TEXT    NOT NULL,
    exhausted_at_ms INTEGER NOT NULL,  -- когда биржа не дала ничего старше; через сутки проверим снова
    PRIMARY KEY (venue, symbol)
);

-- Расхождение цен за монету по парам бирж. blocked_since_ms не NULL: нужна ручная проверка.
CREATE TABLE pair_checks (
    venue_a          TEXT    NOT NULL,
    symbol_a         TEXT    NOT NULL,
    venue_b          TEXT    NOT NULL,
    symbol_b         TEXT    NOT NULL,
    coin             TEXT    NOT NULL,
    samples          INTEGER NOT NULL,
    breaches         INTEGER NOT NULL,  -- сколько раз расхождение выше порога
    max_mismatch     TEXT    NOT NULL,
    last_mismatch    TEXT    NOT NULL,
    last_slot_ms     INTEGER NOT NULL,
    blocked_since_ms INTEGER,
    PRIMARY KEY (venue_a, symbol_a, venue_b, symbol_b)
);

-- Часовые агрегаты: сюда уходят снимки старше raw_retention_days.
CREATE TABLE perp_hourly (
    venue                  TEXT    NOT NULL,
    symbol                 TEXT    NOT NULL,
    hour_ms                INTEGER NOT NULL,
    samples                INTEGER NOT NULL,
    funding_1h_avg         TEXT,
    mark_px_last           TEXT,
    index_px_last          TEXT,
    open_interest_usd_last TEXT,
    volume_24h_usd_last    TEXT,
    book_samples           INTEGER NOT NULL,
    slippage_avg           TEXT,     -- та же форма, что в book_snapshots.slippage
    PRIMARY KEY (venue, symbol, hour_ms)
) WITHOUT ROWID;
