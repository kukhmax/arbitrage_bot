"""Подключение к Telegram (aiogram 3): команды владельца и проверка базы по расписанию."""

import asyncio
import contextlib
import logging
import signal
import sqlite3
from collections.abc import Mapping
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramUnauthorizedError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import BotCommand, Message
from aiogram.utils.token import TokenValidationError

from arb_scanner.bot import cards, lst_cards, messages, pt_cards, watch
from arb_scanner.core.clock import format_warsaw, to_ms, utc_now
from arb_scanner.core.config import Config
from arb_scanner.core.runner import Now
from arb_scanner.lst import report as lst_report
from arb_scanner.paper import report
from arb_scanner.pt import report as pt_report

log = logging.getLogger(__name__)

COMMANDS = {
    "report": "📊 сводка за сутки",
    "paper": "💼 виртуальный счёт; разбор сделки: /paper 1",
    "info": "📚 что это всё значит, словарик",
    "top": "🏆 лучшие пары по разнице ставок",
    "funding": "💱 сигналы сейчас или по монете: /funding BTC",
    "pt": "🔒 PT против займа; разбор сделки: /pt 1",
    "lst": "💧 скидки на стейкинг-токены; разбор сделки: /lst 1",
    "health": "🩺 всё ли собирается",
    "mute": "🔕 молчать N часов: /mute 8",
    "unmute": "🔔 снова присылать сообщения",
    "help": "❓ список команд",
}
HELP_GROUPS = (
    ("📌 Главное", ("report", "paper", "info")),
    ("🔍 Что нашлось сейчас", ("top", "funding", "pt", "lst")),
    ("⚙️ Прочее", ("health", "mute", "unmute", "help")),
)
MAX_MUTE_HOURS = 24 * 7
RETRY_S = 30
HELLO_COOLDOWN = timedelta(minutes=10)  # чтобы цикл перезапусков не засыпал сообщениями


def help_text() -> str:
    lines = [
        "🤖 Я проверяю три способа заработка в DeFi на бумаге: настоящих денег и сделок нет.",
    ]
    for title, names in HELP_GROUPS:
        lines += ["", title, *(f"/{name}: {COMMANDS[name]}" for name in names)]
    return "\n".join(lines)


async def reply(message: Message, text: str) -> None:
    """Ответ любой длины: не влезающее в одно сообщение уходит несколькими."""
    for chunk in watch.chunks(text):
        await message.answer(chunk)


def build_dispatcher(
    config: Config, connection: sqlite3.Connection, chat_id: int | None, *, now: Now = utc_now
) -> Dispatcher:
    dispatcher = Dispatcher()
    owner = Router(name="owner")
    others = Router(name="others")

    if chat_id is None:
        # Настройка: владелец узнаёт свой chat_id. Никаких данных сканера здесь не отдаётся.
        @owner.message(CommandStart())
        async def tell_chat_id(message: Message) -> None:
            await message.answer(
                f"Ваш chat_id: {message.chat.id}\n"
                f"Впишите на сервере в .env: TELEGRAM_CHAT_ID={message.chat.id}\n"
                "и выполните: docker compose up -d"
            )

    else:
        owner.message.filter(F.chat.id == chat_id)

        @owner.message(CommandStart())
        @owner.message(Command("help"))
        async def show_help(message: Message) -> None:
            await reply(message, help_text())

        @owner.message(Command("info"))
        async def show_info(message: Message) -> None:
            await reply(message, messages.info_text())

        @owner.message(Command("top"))
        async def show_top(message: Message) -> None:
            await reply(message, cards.top_text(connection, config, now()))

        @owner.message(Command("funding"))
        async def show_funding(message: Message, command: CommandObject) -> None:
            coin = (command.args or "").strip() or None
            await reply(message, cards.funding_text(connection, config, now(), coin))

        @owner.message(Command("pt"))
        async def show_pt(message: Message, command: CommandObject) -> None:
            text = (command.args or "").strip().removeprefix("#")
            if not text:
                await reply(message, pt_cards.pt_text(connection, config, now()))
            elif text.isascii() and text.isdigit() and len(text) < 10:
                await reply(message, pt_report.trade_text(connection, int(text)))
            else:
                await message.answer("❓ Нужен номер PT-сделки: /pt 1. Все пары: /pt")

        @owner.message(Command("lst"))
        async def show_lst(message: Message, command: CommandObject) -> None:
            text = (command.args or "").strip().removeprefix("#")
            if not text:
                await reply(message, lst_cards.lst_text(connection, config, now()))
            elif text.isascii() and text.isdigit() and len(text) < 10:
                await reply(message, lst_report.trade_text(connection, int(text)))
            else:
                await message.answer("❓ Нужен номер LST-сделки: /lst 1. Все токены: /lst")

        @owner.message(Command("paper"))
        async def show_paper(message: Message, command: CommandObject) -> None:
            text = (command.args or "").strip().removeprefix("#")
            if not text:
                parts = [
                    report.account_text(connection, config, now()),
                    "\n".join(pt_report.account_lines(connection)),
                    "\n".join(lst_report.account_lines(connection)),
                ]
                await reply(message, "\n\n".join(parts))
            elif text.isascii() and text.isdigit() and len(text) < 10:
                await reply(message, report.trade_text(connection, config, int(text)))
            else:
                await message.answer("❓ Нужен номер сделки: /paper 1. Весь счёт: /paper")

        @owner.message(Command("health"))
        async def show_health(message: Message) -> None:
            await reply(message, messages.health_text(connection, config, now()))

        @owner.message(Command("report"))
        async def show_report(message: Message) -> None:
            await reply(message, messages.summary_text(connection, config, now()))

        @owner.message(Command("mute"))
        async def mute(message: Message, command: CommandObject) -> None:
            text = (command.args or str(config.alerts.mute_default_hours)).strip()
            if not (text.isascii() and text.isdigit()) or int(text) > MAX_MUTE_HOURS:
                await message.answer(
                    f"❓ Нужно целое число часов от 0 до {MAX_MUTE_HOURS}: /mute 8"
                )
                return
            until = watch.mute(connection, now(), int(text))
            await message.answer(
                "🔔 Сообщения снова включены."
                if until is None
                else f"🔕 Молчу до {format_warsaw(until)}. Команды работают. Отменить: /unmute"
            )

        @owner.message(Command("unmute"))
        async def unmute(message: Message) -> None:
            watch.mute(connection, now(), 0)
            await message.answer("🔔 Сообщения снова включены.")

        @owner.message()
        async def unknown(message: Message) -> None:
            await message.answer("🤔 Не понял. Список команд: /help")

        @others.message()
        async def stranger(message: Message) -> None:
            log.warning("сообщение из чужого чата %s оставлено без ответа", message.chat.id)

    dispatcher.include_routers(owner, others)
    return dispatcher


async def deliver(
    bot: Bot, chat_id: int, connection: sqlite3.Connection, notices: list[watch.Notice]
) -> int:
    """Отправить по очереди; отметка ставится только после успеха."""
    for sent, notice in enumerate(notices):
        try:
            for chunk in watch.chunks(notice.text):
                await bot.send_message(chat_id, chunk)
        except TelegramAPIError as error:
            log.error("сообщение не отправлено, повторю позже: %s", error)
            return sent
        watch.commit(connection, notice)
    return len(notices)


async def hello(
    bot: Bot, chat_id: int, connection: sqlite3.Connection, config: Config, now: datetime
) -> None:
    last = watch.get_state(connection, "hello_ms")
    if last is not None and to_ms(now) - int(last) < HELLO_COOLDOWN / timedelta(milliseconds=1):
        return
    if watch.muted_until(connection, now) is not None:
        return
    text = (
        f"👋 Бот запущен. Напишу, если сбор остановится, и пришлю сводку в "
        f"{config.alerts.daily_summary_time} по Варшаве. Команды: /help, словарик: /info"
    )
    await deliver(bot, chat_id, connection, [watch.Notice(text, {"hello_ms": str(to_ms(now))})])


async def wait_or_stop(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(seconds):
            await stop.wait()


async def watch_loop(
    bot: Bot,
    chat_id: int,
    connection: sqlite3.Connection,
    config: Config,
    stop: asyncio.Event,
) -> None:
    started_at = utc_now()
    await hello(bot, chat_id, connection, config, started_at)
    while not stop.is_set():
        try:
            notices = watch.pending(connection, config, utc_now(), started_at)
            await deliver(bot, chat_id, connection, notices)
        except Exception:  # база занята или неожиданная ошибка: бот должен жить дальше
            log.exception("проверка не удалась")
        await wait_or_stop(stop, config.alerts.check_every_s)


def parse_chat_id(value: str) -> int | None:
    """Пусто: ещё не настроен. Не число: ошибка настройки."""
    return int(value) if value.strip() else None


async def serve(
    config: Config,
    connection: sqlite3.Connection,
    environ: Mapping[str, str],
    *,
    session: BaseSession | None = None,
    stop: asyncio.Event | None = None,
) -> None:
    """Работает до SIGTERM. Ошибки настройки не роняют процесс в цикл перезапусков."""
    if stop is None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signum, stop.set)

    async def idle(reason: str) -> None:
        log.error("%s. Исправьте .env и выполните: docker compose up -d", reason)
        await stop.wait()

    token = environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return await idle("TELEGRAM_BOT_TOKEN не задан")
    try:
        chat_id = parse_chat_id(environ.get("TELEGRAM_CHAT_ID", ""))
    except ValueError:
        return await idle("TELEGRAM_CHAT_ID должен быть числом")
    try:
        bot = Bot(token, session=session)
    except TokenValidationError:
        return await idle("TELEGRAM_BOT_TOKEN имеет неверный вид")

    try:
        while not stop.is_set():
            try:
                await bot.me()
                await bot.set_my_commands(
                    [BotCommand(command=n, description=t) for n, t in COMMANDS.items()]
                )
                break
            except TelegramUnauthorizedError:
                return await idle("Telegram отверг токен")
            except TelegramNetworkError as error:
                log.warning("Telegram недоступен, повтор через %d с: %s", RETRY_S, error)
                await wait_or_stop(stop, RETRY_S)
        if stop.is_set():
            return
        if chat_id is None:
            log.warning("TELEGRAM_CHAT_ID не задан: напишите боту /start, он ответит номером")

        dispatcher = build_dispatcher(config, connection, chat_id)
        tasks = [
            asyncio.create_task(
                dispatcher.start_polling(
                    bot,
                    allowed_updates=["message"],
                    handle_signals=False,
                    close_bot_session=False,
                )
            )
        ]
        if chat_id is not None:
            tasks.append(asyncio.create_task(watch_loop(bot, chat_id, connection, config, stop)))
        stopping = asyncio.create_task(stop.wait())
        await asyncio.wait([stopping, *tasks], return_when=asyncio.FIRST_COMPLETED)
        stop.set()
        with contextlib.suppress(RuntimeError):  # опрос мог ещё не начаться или уже кончиться
            await dispatcher.stop_polling()
        await asyncio.gather(*tasks)
    finally:
        await bot.session.close()
