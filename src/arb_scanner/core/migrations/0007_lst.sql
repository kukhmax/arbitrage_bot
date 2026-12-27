-- Этап 7: модуль C. Время: мс UTC. Деньги и курсы: текст с Decimal. NULL это нет данных.
-- Все суммы в базовой монете (ETH или SOL), если имя не оканчивается на _usd.

CREATE TABLE lst_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE lst_observations (
    token          TEXT    NOT NULL,  -- wsteth, reth, jitosol, jupsol, msol
    observed_at_ms INTEGER NOT NULL,  -- когда получена котировка
    fair_at_ms     INTEGER NOT NULL,  -- когда получен курс погашения
    fair           TEXT,              -- базовой монеты за 1 токен по протоколу
    price          TEXT,              -- исполнимая цена покупки на наш размер
    size_base      TEXT    NOT NULL,  -- сколько отдавали в котировке
    received       TEXT,              -- сколько токенов получали
    venue          TEXT,              -- где лучшая цена
    route          TEXT,              -- queue, burn, reserve, stake, delayed; NULL: нельзя
    fee            TEXT,
    wait_s         INTEGER,           -- NULL: срок неизвестен
    stress_fee     TEXT,              -- медленный путь на случай кризиса
    stress_wait_s  INTEGER,
    gas_base       TEXT,              -- вход и погашение вместе
    price_usd      TEXT    NOT NULL,  -- цена ETH или SOL, по которой считался размер
    note           TEXT,              -- почему погасить нельзя
    details        TEXT    NOT NULL,  -- JSON: очередь, резерв, эпоха, пауза
    PRIMARY KEY (token, observed_at_ms)
) WITHOUT ROWID;

CREATE INDEX lst_observations_time ON lst_observations (observed_at_ms);

CREATE TABLE lst_assessments (
    token TEXT PRIMARY KEY,
    data  TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE lst_trades (
    id                INTEGER PRIMARY KEY,
    token             TEXT    NOT NULL,
    state             TEXT    NOT NULL CHECK (state IN ('pending','open','closed','cancelled')),
    signal_ms         INTEGER NOT NULL,
    signal_data_ms    INTEGER NOT NULL,  -- вход только по более свежему наблюдению
    forecast_net      TEXT    NOT NULL,
    entry_ms          INTEGER,
    due_ms            INTEGER,           -- когда по сроку очереди получаем базовую монету
    size_base         TEXT,
    received          TEXT,
    fair_entry        TEXT,
    route             TEXT,
    fee               TEXT,
    wait_s            INTEGER,
    gas_base          TEXT,
    price_usd_entry   TEXT,
    hedge_fee         TEXT,              -- открыть и закрыть шорт, доля
    exit_ms           INTEGER,
    fair_exit         TEXT,
    proceeds_base     TEXT,
    pnl_base          TEXT,
    funding_base      TEXT,              -- выплаты шорту за ожидание
    pnl_hedged_base   TEXT,
    price_usd_exit    TEXT,
    pnl_usd           TEXT,              -- без хеджа
    pnl_hedged_usd    TEXT,
    reason            TEXT
);

CREATE UNIQUE INDEX lst_trades_active ON lst_trades (token)
    WHERE state IN ('pending', 'open');
