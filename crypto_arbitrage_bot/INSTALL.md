# 🚀 Инструкция по запуску Crypto Arbitrage Bot

## Пошаговая установка

### 1. Клонирование проекта

```bash
# Создайте директорию для проекта
mkdir crypto_arbitrage_bot
cd crypto_arbitrage_bot

# Скопируйте все файлы проекта в эту директорию
```

### 2. Установка Python 3.13

Убедитесь, что у вас установлен Python 3.13:

```bash
python3.13 --version
```

Если нет, установите:

**Ubuntu/Debian:**
```bash
sudo add-apt-repository ppa:deadsnakes/ppa
sudo apt update
sudo apt install python3.13 python3.13-venv
```

**macOS (через Homebrew):**
```bash
brew install python@3.13
```

### 3. Создание виртуального окружения

```bash
python3.13 -m venv venv
source venv/bin/activate  # На Linux/macOS
# или
venv\Scripts\activate  # На Windows
```

### 4. Установка зависимостей

```bash
pip install --upgrade pip
pip install -r requirements.txt
```

### 5. Создание Telegram бота

1. Откройте Telegram и найдите [@BotFather](https://t.me/BotFather)
2. Отправьте команду `/newbot`
3. Введите название вашего бота (например, "My Arbitrage Bot")
4. Введите username бота (должен заканчиваться на "bot", например, "my_arbitrage_bot")
5. Скопируйте полученный токен (выглядит как `1234567890:ABCdefGHIjklMNOpqrsTUVwxyz`)

### 6. Настройка конфигурации

Создайте файл `.env` на основе `.env.example`:

```bash
cp .env.example .env
```

Отредактируйте `.env` и вставьте ваш токен:

```env
TELEGRAM_BOT_TOKEN=1234567890:ABCdefGHIjklMNOpqrsTUVwxyz
ALERT_THRESHOLD=0.7
ALERT_COOLDOWN=60
TRACKED_SYMBOLS=ALL
MIN_VOLUME_24H=100000
LOG_LEVEL=INFO
```

### 7. Тестовый запуск

Запустите базовую версию бота:

```bash
python3.13 bot.py
```

Или улучшенную версию с отслеживанием новых листингов:

```bash
python3.13 bot_v2.py
```

Вы должны увидеть в консоли:

```
2025-02-09 15:30:00 - __main__ - INFO - Starting exchange connections...
2025-02-09 15:30:01 - exchange_manager - INFO - Connected to Binance
2025-02-09 15:30:01 - exchange_manager - INFO - Connected to OKX
2025-02-09 15:30:02 - __main__ - INFO - Starting Telegram bot...
```

### 8. Первое использование

1. Найдите вашего бота в Telegram по username
2. Отправьте команду `/start`
3. Подпишитесь на уведомления: `/subscribe`
4. Проверьте статус: `/status`

## 🎯 Режимы работы

### Базовая версия (bot.py)

Простая версия с основными функциями:
- Мониторинг всех USDT пар
- Обнаружение арбитража
- Telegram уведомления

```bash
python3.13 bot.py
```

### Расширенная версия (bot_v2.py)

Версия с дополнительными возможностями:
- Отслеживание новых листингов (до 7 дней)
- Фильтрация только новых токенов
- Расширенная статистика
- Больше команд управления

```bash
python3.13 bot_v2.py
```

## 🔧 Тестирование модулей

### Тест отслеживания новых листингов

```bash
python3.13 new_listing_tracker.py
```

Вывод покажет найденные новые листинги:

```
Новых листингов найдено: 45
  - AIUSDT
  - DOGEUSDT
  - MATICUSDT
  ...
```

### Тест детектора арбитража

Создайте тестовый файл `test_arbitrage.py`:

```python
import asyncio
from arbitrage_detector import ArbitrageDetector

async def test():
    detector = ArbitrageDetector(threshold=0.7)
    
    # Тестовые данные
    prices = {
        'BTCUSDT': {
            'Binance': 43250.50,
            'OKX': 43790.80,
            'Bybit': 43400.00
        }
    }
    
    opportunities = detector.find_opportunities(prices)
    
    for opp in opportunities:
        print(f"Найден арбитраж: {opp}")

asyncio.run(test())
```

Запуск:
```bash
python3.13 test_arbitrage.py
```

## 🐳 Запуск через Docker (опционально)

Создайте `Dockerfile`:

```dockerfile
FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["python3.13", "bot_v2.py"]
```

Создайте `docker-compose.yml`:

```yaml
version: '3.8'

services:
  bot:
    build: .
    env_file:
      - .env
    restart: unless-stopped
    logging:
      driver: "json-file"
      options:
        max-size: "10m"
        max-file: "3"
```

Запуск:

```bash
docker-compose up -d
```

Просмотр логов:

```bash
docker-compose logs -f
```

## 📊 Мониторинг и логи

### Просмотр логов в реальном времени

```bash
tail -f bot.log
```

### Настройка уровня логирования

В `.env` измените:

```env
LOG_LEVEL=DEBUG  # Подробные логи
LOG_LEVEL=INFO   # Стандартные логи
LOG_LEVEL=WARNING # Только предупреждения
LOG_LEVEL=ERROR  # Только ошибки
```

## 🔄 Автозапуск (systemd на Linux)

Создайте файл `/etc/systemd/system/crypto-arbitrage-bot.service`:

```ini
[Unit]
Description=Crypto Arbitrage Telegram Bot
After=network.target

[Service]
Type=simple
User=YOUR_USERNAME
WorkingDirectory=/path/to/crypto_arbitrage_bot
Environment="PATH=/path/to/crypto_arbitrage_bot/venv/bin"
ExecStart=/path/to/crypto_arbitrage_bot/venv/bin/python3.13 bot_v2.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Активация:

```bash
sudo systemctl daemon-reload
sudo systemctl enable crypto-arbitrage-bot
sudo systemctl start crypto-arbitrage-bot
sudo systemctl status crypto-arbitrage-bot
```

## ⚠️ Решение проблем

### Ошибка: "Token is invalid"

Проверьте правильность токена в `.env` файле.

### Ошибка подключения к WebSocket

- Проверьте интернет-соединение
- Убедитесь, что порты не заблокированы фаерволом
- Биржи могут временно блокировать WebSocket - бот автоматически переподключится

### Нет уведомлений

1. Проверьте подписку: `/status`
2. Убедитесь, что порог не слишком высокий: `/threshold 0.5`
3. Проверьте фильтр новых листингов: `/filter off`

### Высокое потребление памяти

Ограничьте количество отслеживаемых символов в `config.py`:

```python
TRACKED_SYMBOLS = ['BTCUSDT', 'ETHUSDT', 'SOLUSDT']
```

## 📈 Оптимизация производительности

### Для большого количества пар

1. Увеличьте интервал проверки в `monitor_arbitrage()`:
```python
await asyncio.sleep(2)  # Вместо 1 секунды
```

2. Используйте фильтр новых листингов:
```bash
/filter on
```

### Снижение нагрузки на API

В `new_listing_tracker.py` увеличьте интервал обновления:

```python
await self.listing_tracker.start_periodic_update(interval_hours=3)  # Вместо 1 часа
```

## 🎓 Дополнительные ресурсы

- [Документация aiogram](https://docs.aiogram.dev/)
- [Binance WebSocket API](https://binance-docs.github.io/apidocs/spot/en/#websocket-market-streams)
- [OKX WebSocket API](https://www.okx.com/docs-v5/en/#websocket-api)
- [Telegram Bot API](https://core.telegram.org/bots/api)

---

**Поддержка**: Если возникли вопросы, создайте issue в репозитории проекта.
