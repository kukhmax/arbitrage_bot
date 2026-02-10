"""
Telegram бот для мониторинга арбитражных возможностей криптовалют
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

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


class CryptoArbitrageBot:
    def __init__(self):
        self.bot = Bot(token=TELEGRAM_BOT_TOKEN)
        self.dp = Dispatcher()
        self.exchange_manager = ExchangeManager()
        self.arbitrage_detector = ArbitrageDetector(threshold=ALERT_THRESHOLD)
        self.subscribers: Set[int] = set()
        self.is_monitoring = False
        
        # Регистрация обработчиков команд
        self.dp.message.register(self.cmd_start, Command("start"))
        self.dp.message.register(self.cmd_help, Command("help"))
        self.dp.message.register(self.cmd_subscribe, Command("subscribe"))
        self.dp.message.register(self.cmd_unsubscribe, Command("unsubscribe"))
        self.dp.message.register(self.cmd_status, Command("status"))
        self.dp.message.register(self.cmd_pairs, Command("pairs"))
        self.dp.message.register(self.cmd_threshold, Command("threshold"))
    
    async def cmd_start(self, message: Message):
        """Обработчик команды /start"""
        welcome_text = (
            "🤖 <b>Добро пожаловать в Crypto Arbitrage Bot!</b>\n\n"
            "Я помогу вам отслеживать арбитражные возможности между биржами.\n\n"
            "📊 Поддерживаемые биржи:\n"
            "• Binance\n"
            "• OKX\n"
            "• Bybit\n"
            "• Gate.io\n"
            "• MEXC\n\n"
            "Используйте /help для списка команд."
        )
        await message.answer(welcome_text, parse_mode="HTML")
    
    async def cmd_help(self, message: Message):
        """Обработчик команды /help"""
        help_text = (
            "📋 <b>Доступные команды:</b>\n\n"
            "/start - Запустить бота\n"
            "/subscribe - Подписаться на уведомления\n"
            "/unsubscribe - Отписаться от уведомлений\n"
            "/status - Статус мониторинга\n"
            "/pairs - Список отслеживаемых пар\n"
            "/threshold <число> - Установить порог (по умолчанию 0.7%)\n"
            "/help - Показать эту справку\n\n"
            "💡 После подписки вы будете получать уведомления о расхождениях цен!"
        )
        await message.answer(help_text, parse_mode="HTML")
    
    async def cmd_subscribe(self, message: Message):
        """Подписка на уведомления"""
        user_id = message.from_user.id
        if user_id in self.subscribers:
            await message.answer("✅ Вы уже подписаны на уведомления!")
        else:
            self.subscribers.add(user_id)
            await message.answer(
                "🔔 Вы успешно подписались на уведомления!\n"
                f"Порог срабатывания: {ALERT_THRESHOLD}%"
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
            await message.answer("❌ Вы не были подписаны на уведомления.")
    
    async def cmd_status(self, message: Message):
        """Показать статус мониторинга"""
        prices_count = len(self.exchange_manager.get_all_prices())
        status_text = (
            f"📊 <b>Статус мониторинга:</b>\n\n"
            f"Мониторинг: {'🟢 Активен' if self.is_monitoring else '🔴 Неактивен'}\n"
            f"Отслеживается пар: {prices_count}\n"
            f"Подписчиков: {len(self.subscribers)}\n"
            f"Порог: {ALERT_THRESHOLD}%\n"
        )
        await message.answer(status_text, parse_mode="HTML")
    
    async def cmd_pairs(self, message: Message):
        """Показать список отслеживаемых пар"""
        prices = self.exchange_manager.get_all_prices()
        if not prices:
            await message.answer("❌ Нет данных о торговых парах.")
            return
        
        pairs_text = "📈 <b>Отслеживаемые пары:</b>\n\n"
        for symbol, exchanges in prices.items():
            pairs_text += f"<b>{symbol}</b>\n"
            for exchange, price in exchanges.items():
                pairs_text += f"  • {exchange}: ${price:.6f}\n"
            pairs_text += "\n"
        
        await message.answer(pairs_text, parse_mode="HTML")
    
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
            if new_threshold <= 0:
                await message.answer("❌ Порог должен быть положительным числом.")
                return
            
            self.arbitrage_detector.threshold = new_threshold
            await message.answer(
                f"✅ Порог установлен: {new_threshold}%"
            )
        except ValueError:
            await message.answer("❌ Неверный формат числа.")
    
    async def send_arbitrage_alert(self, opportunity: Dict):
        """Отправка уведомления об арбитраже подписчикам"""
        alert_text = (
            f"🚨 <b>АРБИТРАЖНАЯ ВОЗМОЖНОСТЬ!</b>\n\n"
            f"💰 Пара: <b>{opportunity['symbol']}</b>\n"
            f"📊 Разница: <b>{opportunity['spread_percent']:.2f}%</b>\n\n"
            f"📉 Купить на {opportunity['buy_exchange']}: ${opportunity['buy_price']:.6f}\n"
            f"📈 Продать на {opportunity['sell_exchange']}: ${opportunity['sell_price']:.6f}\n\n"
            f"💵 Потенциальная прибыль: {opportunity['spread_percent']:.2f}%\n"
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
                logger.error(f"Failed to send message to {user_id}: {e}")
    
    async def monitor_arbitrage(self):
        """Основной цикл мониторинга арбитража"""
        logger.info("Starting arbitrage monitoring...")
        self.is_monitoring = True
        
        while self.is_monitoring:
            try:
                prices = self.exchange_manager.get_all_prices()
                opportunities = self.arbitrage_detector.find_opportunities(prices)
                
                for opp in opportunities:
                    logger.info(f"Arbitrage found: {opp}")
                    await self.send_arbitrage_alert(opp)
                
                await asyncio.sleep(1)  # Проверка каждую секунду
                
            except Exception as e:
                logger.error(f"Error in monitoring loop: {e}")
                await asyncio.sleep(5)
    
    async def start(self):
        """Запуск бота и мониторинга"""
        # Запуск подключений к биржам
        await self.exchange_manager.start()
        
        # Запуск мониторинга в фоне
        monitoring_task = asyncio.create_task(self.monitor_arbitrage())
        
        # Запуск бота
        try:
            logger.info("Starting Telegram bot...")
            await self.dp.start_polling(self.bot)
        finally:
            self.is_monitoring = False
            await monitoring_task
            await self.exchange_manager.stop()
            await self.bot.session.close()


async def main():
    bot = CryptoArbitrageBot()
    await bot.start()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot stopped by user")
