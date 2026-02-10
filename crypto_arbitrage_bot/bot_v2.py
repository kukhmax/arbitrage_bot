"""
Улучшенная версия Telegram бота с отслеживанием новых листингов
"""
import asyncio
import logging
from datetime import datetime
from typing import Dict, Set
from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.types import Message

from config import TELEGRAM_BOT_TOKEN, ALERT_THRESHOLD
from exchange_manager import ExchangeManager
from arbitrage_detector import ArbitrageDetector
from new_listing_tracker import NewListingTracker
from database import DatabaseManager
from dashboard import run_dashboard
import threading

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


class CryptoArbitrageBotV2:
    def __init__(self):
        self.bot = Bot(token=TELEGRAM_BOT_TOKEN)
        self.dp = Dispatcher()
        self.exchange_manager = ExchangeManager()
        self.arbitrage_detector = ArbitrageDetector(threshold=ALERT_THRESHOLD)
        self.listing_tracker = NewListingTracker(days_back=90)
        self.db = DatabaseManager()
        
        self.subscribers: Set[int] = set()
        self.new_listing_subscribers: Set[int] = set()
        self.is_monitoring = False
        self.filter_new_only = True  # Фильтр только новых листингов
        
        # Регистрация обработчиков команд
        self._register_handlers()
    
    def _register_handlers(self):
        """Регистрация всех обработчиков команд"""
        self.dp.message.register(self.cmd_start, Command("start"))
        self.dp.message.register(self.cmd_help, Command("help"))
        self.dp.message.register(self.cmd_subscribe, Command("subscribe"))
        self.dp.message.register(self.cmd_unsubscribe, Command("unsubscribe"))
        self.dp.message.register(self.cmd_status, Command("status"))
        self.dp.message.register(self.cmd_pairs, Command("pairs"))
        self.dp.message.register(self.cmd_threshold, Command("threshold"))
        self.dp.message.register(self.cmd_new_listings, Command("new_listings"))
        self.dp.message.register(self.cmd_filter, Command("filter"))
        self.dp.message.register(self.cmd_stats, Command("stats"))
    
    async def cmd_start(self, message: Message):
        """Обработчик команды /start"""
        welcome_text = (
            "🤖 <b>Добро пожаловать в Crypto Arbitrage Bot V2!</b>\n\n"
            "Я помогу вам отслеживать арбитражные возможности между биржами "
            "с фокусом на недавно залистенные токены.\n\n"
            "📊 <b>Поддерживаемые биржи:</b>\n"
            "• Binance\n"
            "• OKX\n"
            "• Bybit\n"
            "• Gate.io\n"
            "• MEXC\n\n"
            "✨ <b>Новые возможности:</b>\n"
            "• Отслеживание новых листингов (до 7 дней)\n"
            "• Фильтрация только новых токенов\n"
            "• Уведомления о новых листингах\n"
            "• Расширенная статистика\n\n"
            "Используйте /help для списка команд."
        )
        await message.answer(welcome_text, parse_mode="HTML")
    
    async def cmd_help(self, message: Message):
        """Обработчик команды /help"""
        help_text = (
            "📋 <b>Доступные команды:</b>\n\n"
            "<b>Основные:</b>\n"
            "/start - Запустить бота\n"
            "/help - Показать эту справку\n"
            "/status - Статус мониторинга\n\n"
            "<b>Подписки:</b>\n"
            "/subscribe - Подписаться на арбитраж\n"
            "/unsubscribe - Отписаться от арбитража\n\n"
            "<b>Настройки:</b>\n"
            "/threshold <число> - Установить порог (0.7%)\n"
            "/filter <on|off> - Фильтр новых листингов\n\n"
            "<b>Информация:</b>\n"
            "/pairs - Список отслеживаемых пар\n"
            "/new_listings - Список новых листингов\n"
            "/stats - Статистика расхождений\n\n"
            "💡 После подписки вы будете получать уведомления о возможностях!"
        )
        await message.answer(help_text, parse_mode="HTML")
    
    async def cmd_subscribe(self, message: Message):
        """Подписка на уведомления"""
        user_id = message.from_user.id
        if user_id in self.subscribers:
            await message.answer("✅ Вы уже подписаны на арбитраж!")
        else:
            self.subscribers.add(user_id)
            filter_status = "только новые листинги" if self.filter_new_only else "все пары"
            await message.answer(
                f"🔔 Вы подписались на уведомления!\n"
                f"📊 Порог (чистая прибыль): {self.arbitrage_detector.threshold}%\n"
                f"🎯 Фильтр: {filter_status}"
            )
            logger.info(f"User {user_id} subscribed")
    
    async def cmd_unsubscribe(self, message: Message):
        """Отписка от уведомлений"""
        user_id = message.from_user.id
        if user_id in self.subscribers:
            self.subscribers.remove(user_id)
            await message.answer("🔕 Вы отписались от уведомлений.")
            logger.info(f"User {user_id} unsubscribed")
        else:
            await message.answer("❌ Вы не были подписаны.")
    
    async def cmd_status(self, message: Message):
        """Показать статус мониторинга"""
        prices_count = len(self.exchange_manager.get_all_prices())
        new_count = len(self.listing_tracker.get_new_symbols())
        
        last_update = self.listing_tracker.last_update
        update_str = last_update.strftime('%H:%M:%S') if last_update else "никогда"
        
        # Получаем статистику из БД
        db_stats = self.db.get_stats()
        total_events = db_stats.get('total_events', 0)
        
        status_text = (
            f"📊 <b>Статус мониторинга:</b>\n\n"
            f"Мониторинг: {'🟢 Активен' if self.is_monitoring else '🔴 Неактивен'}\n"
            f"Отслеживается пар: {prices_count}\n"
            f"Новых листингов: {new_count}\n"
            f"Подписчиков: {len(self.subscribers)}\n"
            f"Порог (чистая прибыль): {self.arbitrage_detector.threshold}%\n"
            f"Комиссия биржи: {self.arbitrage_detector.trading_fee}%\n"
            f"Найдено (История): {total_events}\n"
            f"Фильтр новых: {'✅ Вкл' if self.filter_new_only else '❌ Выкл'}\n"
            f"Обновлено: {update_str}"
        )
        await message.answer(status_text, parse_mode="HTML")
    
    async def cmd_pairs(self, message: Message):
        """Показать список отслеживаемых пар"""
        prices = self.exchange_manager.get_all_prices()
        
        if not prices:
            await message.answer("❌ Нет данных о торговых парах.")
            return
        
        # Фильтруем по новым листингам если включен фильтр
        if self.filter_new_only:
            new_symbols = self.listing_tracker.get_new_symbols()
            prices = {k: v for k, v in prices.items() if k in new_symbols}
        
        if not prices:
            await message.answer("❌ Нет данных с учетом текущего фильтра.")
            return
        
        pairs_text = "📈 <b>Отслеживаемые пары:</b>\n\n"
        for i, (symbol, exchanges) in enumerate(list(prices.items())[:20], 1):  # Лимит 20
            is_new = symbol in self.listing_tracker.get_new_symbols()
            new_badge = " 🆕" if is_new else ""
            
            pairs_text += f"<b>{i}. {symbol}{new_badge}</b>\n"
            for exchange, price in exchanges.items():
                pairs_text += f"  • {exchange}: ${price:.6f}\n"
            pairs_text += "\n"
        
        if len(prices) > 20:
            pairs_text += f"\n... и ещё {len(prices) - 20} пар"
        
        await message.answer(pairs_text, parse_mode="HTML")
    
    async def cmd_new_listings(self, message: Message):
        """Показать новые листинги"""
        new_symbols = self.listing_tracker.get_new_symbols()
        
        if not new_symbols:
            await message.answer(
                "❌ Нет данных о новых листингах.\n"
                "Попробуйте позже, данные обновляются каждый час."
            )
            return
        
        text = f"🆕 <b>Новые листинги (последние 7 дней):</b>\n\n"
        
        for i, symbol in enumerate(sorted(new_symbols)[:50], 1):  # Лимит 50
            # Проверяем наличие цен
            prices = self.exchange_manager.get_all_prices().get(symbol, {})
            exchange_count = len(prices)
            
            if exchange_count > 0:
                text += f"{i}. <b>{symbol}</b> ({exchange_count} бирж)\n"
            else:
                text += f"{i}. {symbol}\n"
        
        if len(new_symbols) > 50:
            text += f"\n... и ещё {len(new_symbols) - 50} листингов"
        
        await message.answer(text, parse_mode="HTML")
    
    async def cmd_threshold(self, message: Message):
        """Установить новый порог срабатывания"""
        try:
            parts = message.text.split()
            if len(parts) < 2:
                await message.answer(
                    "❌ Укажите порог. Пример: /threshold 1.5"
                )
                return
            
            new_threshold = float(parts[1])
            if new_threshold <= 0 or new_threshold > 100:
                await message.answer("❌ Порог должен быть от 0 до 100.")
                return
            
            self.arbitrage_detector.threshold = new_threshold
            await message.answer(
                f"✅ Порог установлен: {new_threshold}%"
            )
        except ValueError:
            await message.answer("❌ Неверный формат числа.")
    
    async def cmd_filter(self, message: Message):
        """Включить/выключить фильтр новых листингов"""
        parts = message.text.split()
        
        if len(parts) < 2:
            status = "включен" if self.filter_new_only else "выключен"
            await message.answer(
                f"📊 Фильтр новых листингов: <b>{status}</b>\n\n"
                f"Используйте:\n"
                f"/filter on - включить\n"
                f"/filter off - выключить",
                parse_mode="HTML"
            )
            return
        
        option = parts[1].lower()
        
        if option == "on":
            self.filter_new_only = True
            await message.answer("✅ Фильтр новых листингов включен")
        elif option == "off":
            self.filter_new_only = False
            await message.answer("✅ Фильтр новых листингов выключен")
        else:
            await message.answer("❌ Используйте: /filter on или /filter off")
    
    async def cmd_stats(self, message: Message):
        """Показать статистику расхождений"""
        prices = self.exchange_manager.get_all_prices()
        
        if not prices:
            await message.answer("❌ Недостаточно данных для статистики.")
            return
        
        # Фильтруем по новым листингам если включен фильтр
        if self.filter_new_only:
            new_symbols = self.listing_tracker.get_new_symbols()
            prices = {k: v for k, v in prices.items() if k in new_symbols}
        
        stats = self.arbitrage_detector.get_statistics(prices)
        
        # Статистика из БД
        db_stats = self.db.get_stats()
        
        text = (
            f"📊 <b>Статистика рынка:</b>\n\n"
            f"Всего отслеживается: {stats['total_symbols']}\n"
            f"Потенциальных возможностей: {stats['opportunities_count']}\n"
            f"История (Всего): {db_stats.get('total_events', 0)}\n"
            f"Макс. профит (История): {db_stats.get('max_profit', 0):.2f}%\n"
            f"Топ пара (История): {db_stats.get('top_pair', 'N/A')}\n\n"
            f"🔝 <b>Топ-10 текущих расхождений (NET Profit):</b>\n"
        )
        
        for i, item in enumerate(stats['top_spreads'][:10], 1):
            is_new = item['symbol'] in self.listing_tracker.get_new_symbols()
            new_badge = " 🆕" if is_new else ""
            
            text += (
                f"{i}. <b>{item['symbol']}{new_badge}</b>\n"
                f"   Спред: {item['spread_percent']:.2f}%\n"
                f"   Чистая прибыль: <b>{item['net_profit_percent']:.2f}%</b>\n"
                f"   Биржи: {', '.join(item['exchanges'])}\n\n"
            )
        
        await message.answer(text, parse_mode="HTML")
    
    async def send_arbitrage_alert(self, opportunity: Dict):
        """Отправка уведомления об арбитраже"""
        # Сохранение в БД
        self.db.save_opportunity(opportunity)
        
        is_new = opportunity['symbol'] in self.listing_tracker.get_new_symbols()
        new_badge = " 🆕 НОВЫЙ ЛИСТИНГ!" if is_new else ""
        
        alert_text = (
            f"🚨 <b>АРБИТРАЖНАЯ ВОЗМОЖНОСТЬ!{new_badge}</b>\n\n"
            f"💰 Пара: <b>{opportunity['symbol']}</b>\n"
            f"📊 Спред: {opportunity['spread_percent']:.2f}%\n"
            f"💵 <b>Чистая прибыль: {opportunity['net_profit_percent']:.2f}%</b>\n\n"
            f"📉 Купить на {opportunity['buy_exchange']}: ${opportunity['buy_price']:.6f}\n"
            f"📈 Продать на {opportunity['sell_exchange']}: ${opportunity['sell_price']:.6f}\n\n"
            f"⏰ {datetime.now().strftime('%H:%M:%S')}"
        )
        
        for user_id in self.subscribers:
            try:
                await self.bot.send_message(
                    chat_id=user_id,
                    text=alert_text,
                    parse_mode="HTML"
                )
            except Exception as e:
                logger.error(f"Failed to send to {user_id}: {e}")
    
    async def monitor_arbitrage(self):
        """Основной цикл мониторинга"""
        logger.info("Starting arbitrage monitoring...")
        self.is_monitoring = True
        
        while self.is_monitoring:
            try:
                prices = self.exchange_manager.get_all_prices()
                
                # Фильтруем по новым листингам если включен фильтр
                if self.filter_new_only:
                    new_symbols = self.listing_tracker.get_new_symbols()
                    prices = {k: v for k, v in prices.items() if k in new_symbols}
                
                opportunities = self.arbitrage_detector.find_opportunities(prices)
                
                for opp in opportunities:
                    logger.info(f"Arbitrage: {opp['symbol']} {opp['spread_percent']:.2f}%")
                    await self.send_arbitrage_alert(opp)
                
                await asyncio.sleep(1)
                
            except Exception as e:
                logger.error(f"Error in monitoring: {e}")
                await asyncio.sleep(5)
    
    async def _periodic_listing_update(self):
        """Периодическое обновление списка и синхронизация с ExchangeManager"""
        while self.is_monitoring:
            try:
                # Ждем 1 час (3600 сек)
                await asyncio.sleep(3600)
                
                logger.info("Executing periodic listing update...")
                new_tokens = await self.listing_tracker.update_new_listings()
                
                if new_tokens:
                    self.exchange_manager.update_target_symbols(new_tokens)
                    
            except Exception as e:
                logger.error(f"Error in periodic update: {e}")
                await asyncio.sleep(300)

    def start_dashboard_thread(self):
        """Запуск дашборда в отдельном потоке"""
        dashboard_thread = threading.Thread(target=run_dashboard, daemon=True)
        dashboard_thread.start()
        logger.info("Web dashboard started in background thread")

    async def start(self):
        """Запуск бота"""
        # Инициализация БД
        self.db.init_db()
        
        # Запуск веб-дашборда
        self.start_dashboard_thread()
        
        # Первичное обновление новых листингов
        await self.listing_tracker.update_new_listings()
        
        # Запуск подключений к биржам (с фильтром по BingX)
        initial_targets = self.listing_tracker.get_new_symbols()
        logger.info(f"Initializing ExchangeManager with {len(initial_targets)} target symbols")
        await self.exchange_manager.start(target_symbols=initial_targets)
        
        # Запуск периодического обновления листингов и синхронизации (каждый час)
        listing_update_task = asyncio.create_task(
            self._periodic_listing_update()
        )
        
        # Запуск мониторинга арбитража
        monitoring_task = asyncio.create_task(self.monitor_arbitrage())
        
        # Запуск Telegram бота
        try:
            logger.info("Starting Telegram bot...")
            await self.dp.start_polling(self.bot)
        finally:
            self.is_monitoring = False
            await monitoring_task
            listing_update_task.cancel()
            await self.exchange_manager.stop()
            await self.bot.session.close()


async def main():
    bot = CryptoArbitrageBotV2()
    await bot.start()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot stopped by user")
