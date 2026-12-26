-- 30-минутные свечи для расчёта разницы цен между биржами и расстояния до ликвидации.
-- Lighter и Extended: mark-цена. Hyperliquid свечей по mark не отдаёт: это цена сделок.
CREATE TABLE price_candles (
    venue   TEXT    NOT NULL,
    symbol  TEXT    NOT NULL,
    open_ms INTEGER NOT NULL,  -- начало интервала, UTC
    open    TEXT    NOT NULL,  -- за единицу биржи, не за монету
    high    TEXT    NOT NULL,
    low     TEXT    NOT NULL,
    close   TEXT    NOT NULL,
    PRIMARY KEY (venue, symbol, open_ms)
) WITHOUT ROWID;
