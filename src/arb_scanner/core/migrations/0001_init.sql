-- Журнал запусков сбора и состояние источников. Время: миллисекунды UTC.
CREATE TABLE collection_runs (
    id             INTEGER PRIMARY KEY,
    source         TEXT    NOT NULL,
    started_at_ms  INTEGER NOT NULL,
    finished_at_ms INTEGER NOT NULL,
    ok             INTEGER NOT NULL CHECK (ok IN (0, 1)),
    rows_written   INTEGER,            -- NULL при сбое: сколько записано, неизвестно
    error          TEXT
);

CREATE INDEX collection_runs_source_time ON collection_runs (source, started_at_ms);

CREATE TABLE source_status (
    source               TEXT    PRIMARY KEY,
    last_success_at_ms   INTEGER,
    last_error_at_ms     INTEGER,
    last_error           TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0
);
