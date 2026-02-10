# 🔌 Интеграция MEXC

## Почему MEXC важна для арбитража?

MEXC (ранее MXC) - это криптовалютная биржа, которая особенно известна:

1. **Ранние листинги** - MEXC часто листит новые токены раньше других крупных бирж
2. **Большой выбор альткоинов** - более 2000 торговых пар
3. **Нулевая комиссия maker** - 0% за лимитные ордера (maker orders)
4. **Высокая ликвидность** для новых токенов

Это делает MEXC идеальной биржей для поиска арбитражных возможностей на новых листингах!

## WebSocket API MEXC

### Эндпоинт
```
wss://wbs.mexc.com/ws
```

### Формат подписки

```json
{
  "method": "SUBSCRIPTION",
  "params": ["spot@public.miniTickers.v3.api"]
}
```

### Формат данных

MEXC отправляет обновления цен в следующем формате:

```json
{
  "c": "spot@public.miniTickers.v3.api",
  "d": {
    "deals": [
      {
        "s": "BTCUSDT",      // Символ
        "p": "43250.50",     // Последняя цена
        "t": 1707494400000,  // Timestamp
        "v": "1234.56"       // Объем
      }
    ]
  },
  "t": 1707494400123
}
```

### Особенности реализации

В нашем боте для MEXC:

```python
async def connect_mexc(self):
    """Подключение к MEXC WebSocket"""
    url = "wss://wbs.mexc.com/ws"
    
    while True:
        try:
            async with websockets.connect(url) as ws:
                logger.info("Connected to MEXC")
                
                # Подписка на все мини-тикеры
                subscribe_msg = {
                    "method": "SUBSCRIPTION",
                    "params": ["spot@public.miniTickers.v3.api"]
                }
                await ws.send(json.dumps(subscribe_msg))
                
                async for message in ws:
                    data = json.loads(message)
                    
                    # Данные в поле 'd'
                    if 'd' in data and isinstance(data['d'], dict):
                        deals = data['d'].get('deals', [])
                        for ticker in deals:
                            symbol = ticker['s']  # BTCUSDT
                            price = float(ticker['p'])
                            
                            if symbol.endswith('USDT'):
                                self.update_price('MEXC', symbol, price)
        except Exception as e:
            logger.error(f"MEXC connection error: {e}")
            await asyncio.sleep(5)
```

## REST API для новых листингов

### Эндпоинт exchangeInfo
```
GET https://api.mexc.com/api/v3/exchangeInfo
```

### Пример ответа

```json
{
  "timezone": "UTC",
  "serverTime": 1707494400000,
  "symbols": [
    {
      "symbol": "BTCUSDT",
      "status": "ENABLED",
      "baseAsset": "BTC",
      "quoteAsset": "USDT",
      "baseAssetPrecision": 8,
      "quotePrecision": 8
    }
  ]
}
```

### Получение новых листингов

```python
async def fetch_mexc_new_listings(self) -> Set[str]:
    """Получить новые листинги с MEXC"""
    url = "https://api.mexc.com/api/v3/exchangeInfo"
    
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            data = await response.json()
            
            new_symbols = set()
            for symbol_info in data.get('symbols', []):
                symbol = symbol_info.get('symbol', '')
                
                if symbol.endswith('USDT') and symbol_info.get('status') == 'ENABLED':
                    new_symbols.add(symbol)
            
            return new_symbols
```

## Комиссии MEXC

### Торговые комиссии
- **Maker**: 0% (!) - огромное преимущество для арбитража
- **Taker**: 0.1%

### VIP уровни
MEXC предлагает еще более низкие комиссии для VIP пользователей:
- VIP 1: Maker 0%, Taker 0.09%
- VIP 2: Maker 0%, Taker 0.08%
- И так далее...

## Примеры арбитражных возможностей с MEXC

### Пример 1: Ранний листинг

```
Новый токен NEWUSDT:
- MEXC: $0.50 (залистен первым)
- Binance: еще не залистен
- OKX: еще не залистен

После листинга на других биржах:
- MEXC: $0.50
- Binance: $0.55 (+10%)
- OKX: $0.53 (+6%)

Возможность: Купить на MEXC, продать на Binance/OKX
```

### Пример 2: Разница комиссий

```
BTCUSDT арбитраж:
Покупка на MEXC (0% maker): $43,250
Продажа на Gate.io: $43,400

Расчет прибыли:
- Спред: 0.35%
- Комиссия MEXC (maker): 0%
- Комиссия Gate.io (taker): 0.2%
- Чистая прибыль: ~0.15%
```

## Особенности работы с MEXC

### ✅ Преимущества
1. Ранние листинги новых токенов
2. Нулевая комиссия maker
3. Широкий выбор торговых пар
4. Быстрый WebSocket

### ⚠️ Предупреждения
1. **Ликвидность**: На новых парах может быть низкая ликвидность
2. **Проскальзывание**: Проверяйте глубину стакана перед крупными сделками
3. **Волатильность**: Новые токены очень волатильны
4. **KYC**: Требуется верификация для вывода средств

## Дополнительные эндпоинты MEXC

### Ticker 24h
```
GET https://api.mexc.com/api/v3/ticker/24hr?symbol=BTCUSDT
```

### Orderbook
```
GET https://api.mexc.com/api/v3/depth?symbol=BTCUSDT&limit=100
```

### Klines (свечи)
```
GET https://api.mexc.com/api/v3/klines?symbol=BTCUSDT&interval=1m
```

## Использование в боте

### Включение MEXC

В `config.py`:
```python
ENABLED_EXCHANGES = {
    'binance': True,
    'okx': True,
    'bybit': True,
    'gateio': True,
    'mexc': True,  # ✅ Включено
}
```

### Проверка подключения

Запустите бот и проверьте логи:
```
2025-02-09 15:30:00 - exchange_manager - INFO - Connected to MEXC
2025-02-09 15:30:01 - exchange_manager - DEBUG - MEXC BTCUSDT: $43250.50
```

### Команда в Telegram
```
/status
```

Вывод:
```
📊 Статус мониторинга:
Мониторинг: 🟢 Активен
Отслеживается пар: 1250
Новых листингов: 45
Подписчиков: 1
Порог: 0.7%
```

## Стратегии арбитража с MEXC

### Стратегия 1: Охота за новыми листингами
1. Мониторить новые листинги на MEXC
2. При обнаружении нового токена - проверить цены
3. Если токен появляется на других биржах - искать расхождения

### Стратегия 2: Преимущество нулевой комиссии
1. Использовать MEXC для покупки (0% maker fee)
2. Продавать на биржах с более высокой ценой
3. Экономия на комиссиях увеличивает прибыль

### Стратегия 3: Триангулярный арбитраж
1. MEXC → Binance → OKX → MEXC
2. Использовать разницу цен между тремя биржами
3. MEXC выгодна из-за низких комиссий

## Полезные ссылки

- [MEXC API Документация](https://mexcdevelop.github.io/apidocs/spot_v3_en/)
- [MEXC WebSocket Документация](https://mexcdevelop.github.io/apidocs/spot_v3_en/#websocket-market-data)
- [MEXC Комиссии](https://www.mexc.com/fee)
- [MEXC Листинги](https://www.mexc.com/exchange)

## Заключение

MEXC - отличное дополнение к арбитражному боту благодаря:
- Ранним листингам
- Нулевой комиссии maker
- Хорошему WebSocket API

Интеграция уже настроена и готова к использованию! 🚀
