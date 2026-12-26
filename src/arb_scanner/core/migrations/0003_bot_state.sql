-- Что бот уже сообщил и до какого времени молчит. Переживает перезапуски и пересборку.
CREATE TABLE bot_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
