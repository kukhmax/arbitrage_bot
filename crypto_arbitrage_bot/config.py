"""
Конфигурация бота
"""
import os
from dotenv import load_dotenv

load_dotenv()

# Telegram Bot Token (получить у @BotFather)
TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', 'YOUR_BOT_TOKEN_HERE')

# Список отслеживаемых бирж (Futures)
TRACKED_EXCHANGES = [
    'gate', 'kucoin', 'bitget', 'okx', 'bingx', 'htx', 'bitmart', 'binance', 'bybit'
]

# Тип рынка
MARKET_TYPE = 'swap'  # 'spot' или 'swap' (futures)

# Порог для уведомлений (в процентах)
ALERT_THRESHOLD = float(os.getenv('ALERT_THRESHOLD', '0.4'))

# Комиссия биржи (в процентах) - для фьючерсов обычно ниже
DEFAULT_TRADING_FEE = float(os.getenv('DEFAULT_TRADING_FEE', '0.06'))

# Список торговых пар для отслеживания (по умолчанию все USDT пары)
# Можно указать конкретные пары: ['BTCUSDT', 'ETHUSDT', 'SOLUSDT']
TRACKED_SYMBOLS = os.getenv('TRACKED_SYMBOLS', 'ALL').split(',')

# Минимальный объем торгов для фильтрации (опционально)
MIN_VOLUME_24H = float(os.getenv('MIN_VOLUME_24H', '100000'))

# Биржи для мониторинга
ENABLED_EXCHANGES = {
    'binance': True,
    'okx': True,
    'bybit': True,
    'gateio': True,
    'mexc': True,
}

# Логирование
LOG_LEVEL = os.getenv('LOG_LEVEL', 'INFO')
