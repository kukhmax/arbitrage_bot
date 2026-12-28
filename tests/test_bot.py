"""Бот на поддельном Telegram: кому отвечает, когда пишет сам и что не теряет."""

import asyncio
import logging
import sqlite3
from collections.abc import AsyncGenerator, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramNetworkError, TelegramUnauthorizedError
from aiogram.methods import GetMe, GetUpdates, SendMessage, SetMyCommands, TelegramMethod
from aiogram.types import Chat, Message, MessageEntity, Update, User
from helpers import BASE, FakeClock
from test_collect import CONFIG_PATH, cycle, make_venues

from arb_scanner.bot import app, messages, watch
from arb_scanner.core import db
from arb_scanner.core.config import Config, load_config
from arb_scanner.sources import job_names

OWNER = 111
TOKEN = "123456:TEST-token-value"


class FakeTelegram(BaseSession):
    """Вместо сети: запоминает отправленное и отдаёт заготовленные входящие."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[tuple[int, str]] = []
        self.inbox: list[Update] = []
        self.offline = False
        self.unauthorized = False

    async def make_request(
        self,
        bot: Bot,
        method: TelegramMethod[Any],
        timeout: int | None = None,  # noqa: ASYNC109 (сигнатура aiogram)
    ) -> Any:
        if self.offline:
            raise TelegramNetworkError(method=method, message="нет сети")
        if self.unauthorized:
            raise TelegramUnauthorizedError(method=method, message="Unauthorized")
        match method:
            case GetMe():
                return User(id=1, is_bot=True, first_name="scanner", username="scanner_bot")
            case SetMyCommands():
                return True
            case GetUpdates():
                await asyncio.sleep(0.01)
                updates, self.inbox = self.inbox, []
                return updates
            case SendMessage():
                assert isinstance(method.chat_id, int)
                chat = Chat(id=method.chat_id, type="private")
                self.sent.append((chat.id, method.text))
                return Message(message_id=len(self.sent), date=BASE, chat=chat)
        raise AssertionError(f"неожиданный метод {type(method).__name__}")

    async def close(self) -> None:
        pass

    async def stream_content(self, *args: Any, **kwargs: Any) -> AsyncGenerator[bytes]:
        yield b""


def incoming(text: str, chat_id: int = OWNER) -> Update:
    command = MessageEntity(type="bot_command", offset=0, length=len(text.split()[0]))
    return Update(
        update_id=1,
        message=Message(
            message_id=1,
            date=BASE,
            chat=Chat(id=chat_id, type="private"),
            from_user=User(id=chat_id, is_bot=False, first_name="x"),
            text=text,
            entities=[command] if text.startswith("/") else None,
        ),
    )


@pytest.fixture
def config(tmp_path: Path) -> Config:
    loaded = load_config(CONFIG_PATH)
    collection = loaded.collection.model_copy(update={"history_days": 2})
    return loaded.model_copy(
        update={"collection": collection, "database_path": tmp_path / "bot.db"}
    )


@pytest.fixture
def connection(config: Config) -> Iterator[sqlite3.Connection]:
    conn = db.connect(config.database_path)
    db.migrate(conn, now=BASE)
    yield conn
    conn.close()


def record(connection: sqlite3.Connection, at: datetime, *sources: str, error: str = "") -> None:
    for source in sources or job_names():
        db.record_run(
            connection,
            source=source,
            started_at=at,
            finished_at=at,
            rows_written=None if error else 1,
            error=error or None,
        )


def minutes(value: float) -> timedelta:
    return timedelta(minutes=value)


def test_silent_source_is_reported_once_reminded_and_recovered(
    connection: sqlite3.Connection, config: Config
) -> None:
    others = [name for name in job_names() if name != "lighter"]
    started = BASE - timedelta(hours=1)
    record(connection, BASE)

    def check(after: timedelta) -> list[watch.Notice]:
        record(connection, BASE + after, *others)
        return watch.source_notices(connection, config, BASE + after, started)

    assert check(minutes(15)) == []
    record(connection, BASE + minutes(15), "lighter", error="TimeoutError: <read>")
    (notice,) = check(minutes(16))
    assert "lighter" in notice.text and "extended" not in notice.text
    assert "сбоев подряд 1: TimeoutError: <read>" in notice.text
    (again,) = check(minutes(17))  # первое не отправлено: предложат снова
    assert "lighter" in again.text

    watch.commit(connection, notice)
    assert check(minutes(18)) == []
    (reminder,) = check(minutes(16) + timedelta(hours=4))
    watch.commit(connection, reminder)

    later = timedelta(hours=5)
    record(connection, BASE + later, "lighter")
    (recovered,) = check(later)
    assert recovered.text == "✅ Сбор восстановился: lighter"
    watch.commit(connection, recovered)
    assert check(later + minutes(1)) == []


def test_no_alarm_right_after_start_even_if_data_is_old(
    connection: sqlite3.Connection, config: Config
) -> None:
    record(connection, BASE - timedelta(hours=1), "hyperliquid")  # сервер был выключен
    assert watch.source_notices(connection, config, BASE + minutes(14), BASE) == []
    (notice,) = watch.source_notices(connection, config, BASE + minutes(16), BASE)
    assert "hyperliquid: последний успех 25.12.2026 12:00 CET" in notice.text
    assert "lighter: успехов ещё не было" in notice.text


def test_mute_delays_messages_without_losing_them(
    connection: sqlite3.Connection, config: Config
) -> None:
    started = BASE - timedelta(hours=1)
    watch.set_state(connection, "summary_date", "2026-12-25")
    record(connection, BASE, "backup")  # копия свежая: речь только о сборе
    watch.mute(connection, BASE, 2)
    assert watch.pending(connection, config, BASE + timedelta(hours=1), started) == []
    notices = watch.pending(connection, config, BASE + timedelta(hours=2), started)
    assert len(notices) == 1 and "Нет успешного сбора" in notices[0].text


def block(connection: sqlite3.Connection, coin: str, *, blocked: bool = True) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO pair_checks VALUES "
        "('extended', ?, 'hyperliquid', ?, ?, 1, 1, '0.05', '0.043', 0, ?)",
        (f"{coin}-USD", coin, coin, 0 if blocked else None),
    )


def test_only_new_blocked_pairs_are_news(connection: sqlite3.Connection, config: Config) -> None:
    block(connection, "PRL")
    assert watch.pair_notices(connection, config) == []  # была заблокирована до запуска бота

    block(connection, "DYM")
    (notice,) = watch.pair_notices(connection, config)
    assert "DYM: extended DYM-USD / hyperliquid DYM, сейчас 4,30%" in notice.text
    assert "PRL" not in notice.text
    watch.commit(connection, notice)
    assert watch.pair_notices(connection, config) == []

    block(connection, "DYM", blocked=False)
    assert watch.pair_notices(connection, config) == []
    block(connection, "DYM")
    assert len(watch.pair_notices(connection, config)) == 1


def test_summary_goes_once_a_day_after_nine_in_warsaw(
    connection: sqlite3.Connection, config: Config
) -> None:
    nine = BASE.replace(day=26, hour=8)  # 09:00 по Варшаве зимой
    assert watch.summary_notices(connection, config, nine - minutes(1)) == []
    (notice,) = watch.summary_notices(connection, config, nine)
    watch.commit(connection, notice)
    assert watch.summary_notices(connection, config, nine + timedelta(hours=5)) == []
    assert len(watch.summary_notices(connection, config, nine + timedelta(days=1))) == 1


def test_texts_are_built_from_collected_data(
    connection: sqlite3.Connection, config: Config
) -> None:
    clock = FakeClock()
    venues = make_venues(clock)
    venues[1].prices["BTC"] = "52000"  # пара BTC блокируется
    for _ in range(3):
        cycle(connection, config, venues, clock)
        clock.seconds += 300
    text = messages.summary_text(connection, config, clock.utc())
    assert "Пропуски за 0,2 ч: снимки 0,00%, стаканы 0,00%" in text
    assert "сбоев 0" in text
    assert "hyperliquid 2/2" in text  # история нужна только общим монетам
    assert "Заблокированные пары: BTC" in text
    assert "свободно на диске" in text
    health = messages.health_text(connection, config, clock.utc())
    assert "✅ hyperliquid: свежие" in health and "❔ extended: нет данных" in health


def answers(
    config: Config,
    connection: sqlite3.Connection,
    *updates: Update,
    chat_id: int | None = OWNER,
    at: datetime = BASE,
) -> list[tuple[int, str]]:
    telegram = FakeTelegram()

    async def scenario() -> None:
        bot = Bot(TOKEN, session=telegram)
        dispatcher = app.build_dispatcher(config, connection, chat_id, now=lambda: at)
        for update in updates:
            await dispatcher.feed_update(bot, update)

    asyncio.run(scenario())
    return telegram.sent


def test_bot_answers_only_the_owner(
    connection: sqlite3.Connection, config: Config, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        sent = answers(
            config,
            connection,
            incoming("/health", chat_id=999),
            incoming("/report", chat_id=999),
            incoming("/mute 100", chat_id=999),
            incoming("привет", chat_id=999),
        )
    assert sent == []
    assert watch.muted_until(connection, BASE) is None
    assert "чужого чата 999" in caplog.text


def test_owner_commands(connection: sqlite3.Connection, config: Config) -> None:
    texts = [
        text
        for _, text in answers(
            config,
            connection,
            *map(incoming, ["/help", "/health", "/report", "/pt", "/top", "что?", "/lst", "/info"]),
        )
    ]
    assert "/health" in texts[0]
    assert texts[1].startswith("🩺 Состояние сбора")
    assert texts[2].startswith("📊 Сводка")
    assert "ещё не посчитаны" in texts[3] and "ещё не посчитаны" in texts[4]
    assert "/help" in texts[5] and "LST ещё не посчитаны" in texts[6]
    assert all(f"/{name}: " in texts[0] for name in app.COMMANDS)  # ни одна не потерялась
    assert "Настоящих денег" in texts[7] and "HF" in texts[7]


def test_long_texts_are_split_for_telegram() -> None:
    blocks = [f"блок {i}\n" + "х" * 900 for i in range(10)]
    parts = watch.chunks("\n\n".join(blocks))
    assert len(parts) == 3 and all(len(part) <= watch.MESSAGE_CHARS for part in parts)
    assert "\n\n".join(parts) == "\n\n".join(blocks)  # ничего не выпало

    huge = "\n".join(["y" * 100] * 100)  # один блок без пустых строк режется по строкам
    pieces = watch.chunks(huge)
    assert len(pieces) == 3 and all(len(p) <= watch.MESSAGE_CHARS for p in pieces)
    assert "\n".join(pieces).replace("\n\n", "\n") == huge


def test_summary_says_whether_anything_is_wrong(
    connection: sqlite3.Connection, config: Config
) -> None:
    text = messages.summary_text(connection, config, BASE)  # сбора ещё не было
    assert "⚠️ Есть проблема" in text and "📚 Непонятные слова: /info" in text
    assert messages.progress(0, 30) == "▱" * 10
    assert messages.progress(15, 30) == "▰" * 5 + "▱" * 5
    assert messages.progress(45, 30) == "▰" * 10


def test_mute_and_unmute_commands(connection: sqlite3.Connection, config: Config) -> None:
    sent = answers(config, connection, incoming("/mute 3"))
    assert "Молчу до 25.12.2026 16:00 CET" in sent[0][1]
    assert watch.muted_until(connection, BASE) == BASE + timedelta(hours=3)
    for bad in ("/mute -1", "/mute 1000", "/mute час"):
        assert "Нужно целое число" in answers(config, connection, incoming(bad))[0][1]
    assert "включены" in answers(config, connection, incoming("/unmute"))[0][1]
    assert watch.muted_until(connection, BASE) is None
    answers(config, connection, incoming("/mute"))
    assert watch.muted_until(connection, BASE) == BASE + timedelta(hours=8)


def test_without_chat_id_the_bot_only_tells_the_number(
    connection: sqlite3.Connection, config: Config
) -> None:
    sent = answers(
        config,
        connection,
        incoming("/health", chat_id=555),
        incoming("/start", chat_id=555),
        chat_id=None,
    )
    assert len(sent) == 1 and "TELEGRAM_CHAT_ID=555" in sent[0][1]
    assert "hyperliquid" not in sent[0][1]


def test_failed_send_is_retried_later(connection: sqlite3.Connection) -> None:
    telegram = FakeTelegram()
    notice = watch.Notice("проверка", remember={"flag": "1"})

    async def scenario() -> None:
        bot = Bot(TOKEN, session=telegram)
        telegram.offline = True
        assert await app.deliver(bot, OWNER, connection, [notice]) == 0
        assert watch.get_state(connection, "flag") is None
        telegram.offline = False
        assert await app.deliver(bot, OWNER, connection, [notice]) == 1
        assert watch.get_state(connection, "flag") == "1"

    asyncio.run(scenario())


def test_serve_polls_reports_and_stops(connection: sqlite3.Connection, config: Config) -> None:
    telegram = FakeTelegram()
    telegram.inbox = [incoming("/help")]
    environ = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": str(OWNER)}

    async def scenario() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(
            app.serve(config, connection, environ, session=telegram, stop=stop)
        )
        async with asyncio.timeout(10):
            while not (  # noqa: ASYNC110 (ждём оба сообщения)
                any("Бот запущен" in text for _, text in telegram.sent)
                and any("/health" in text for _, text in telegram.sent)
            ):
                await asyncio.sleep(0.01)
            stop.set()
            await task

    asyncio.run(scenario())
    assert {chat for chat, _ in telegram.sent} == {OWNER}


@pytest.mark.parametrize(
    ("environ", "unauthorized", "message"),
    [
        ({}, False, "TELEGRAM_BOT_TOKEN не задан"),
        ({"TELEGRAM_BOT_TOKEN": "кривой"}, False, "неверный вид"),
        ({"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": "@me"}, False, "должен быть числом"),
        ({"TELEGRAM_BOT_TOKEN": TOKEN}, True, "отверг токен"),
    ],
)
def test_setup_mistakes_are_explained_and_do_not_crash(
    connection: sqlite3.Connection,
    config: Config,
    caplog: pytest.LogCaptureFixture,
    environ: dict[str, str],
    unauthorized: bool,
    message: str,
) -> None:
    telegram = FakeTelegram()
    telegram.unauthorized = unauthorized

    async def scenario() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(
            app.serve(config, connection, environ, session=telegram, stop=stop)
        )
        await asyncio.sleep(0.05)
        assert not task.done()  # ждёт, а не падает
        stop.set()
        async with asyncio.timeout(5):
            await task

    asyncio.run(scenario())
    assert message in caplog.text
    assert TOKEN not in caplog.text
    assert telegram.sent == []
