"""
Менеджер подключений к биржам через WebSocket
"""
import asyncio
import json
import logging
from typing import Dict, List
import websockets
from datetime import datetime

logger = logging.getLogger(__name__)


class ExchangeManager:
    """Управление WebSocket подключениями к нескольким биржам"""
    
    def __init__(self):
        self.prices: Dict[str, Dict[str, float]] = {}  # {symbol: {exchange: price}}
        self.connections = {}
        self.symbols = []  # Будет заполнено новыми листингами
        
    async def start(self):
        """Запуск всех подключений"""
        logger.info("Starting exchange connections...")
        
        # Запуск подключений к биржам
        tasks = [
            self.connect_binance(),
            self.connect_okx(),
            self.connect_bybit(),
            self.connect_gateio(),
            self.connect_mexc(),
        ]
        
        await asyncio.gather(*tasks, return_exceptions=True)
    
    async def stop(self):
        """Остановка всех подключений"""
        logger.info("Stopping exchange connections...")
        for ws in self.connections.values():
            if ws and not ws.closed:
                await ws.close()
    
    def update_price(self, exchange: str, symbol: str, price: float):
        """Обновление цены"""
        if symbol not in self.prices:
            self.prices[symbol] = {}
        self.prices[symbol][exchange] = price
        logger.debug(f"{exchange} {symbol}: ${price}")
    
    def get_all_prices(self) -> Dict[str, Dict[str, float]]:
        """Получить все текущие цены"""
        return self.prices.copy()
    
    # ==================== BINANCE ====================
    async def connect_binance(self):
        """Подключение к Binance WebSocket"""
        url = "wss://stream.binance.com:9443/ws"
        
        while True:
            try:
                async with websockets.connect(url) as ws:
                    logger.info("Connected to Binance")
                    self.connections['binance'] = ws
                    
                    # Подписка на все мини-тикеры
                    subscribe_msg = {
                        "method": "SUBSCRIBE",
                        "params": ["!miniTicker@arr"],
                        "id": 1
                    }
                    await ws.send(json.dumps(subscribe_msg))
                    
                    async for message in ws:
                        try:
                            data = json.loads(message)
                            if isinstance(data, list):
                                for ticker in data:
                                    if 'c' in ticker and 's' in ticker:
                                        symbol = ticker['s']  # BTCUSDT
                                        price = float(ticker['c'])
                                        
                                        # Фильтр новых листингов (можно настроить)
                                        if symbol.endswith('USDT'):
                                            self.update_price('Binance', symbol, price)
                        except Exception as e:
                            logger.error(f"Binance parse error: {e}")
                            
            except Exception as e:
                logger.error(f"Binance connection error: {e}")
                await asyncio.sleep(5)
    
    # ==================== OKX ====================
    async def connect_okx(self):
        """Подключение к OKX WebSocket"""
        url = "wss://ws.okx.com:8443/ws/v5/public"
        
        while True:
            try:
                async with websockets.connect(url) as ws:
                    logger.info("Connected to OKX")
                    self.connections['okx'] = ws
                    
                    # Подписка на все тикеры SPOT
                    subscribe_msg = {
                        "op": "subscribe",
                        "args": [
                            {
                                "channel": "tickers",
                                "instType": "SPOT"
                            }
                        ]
                    }
                    await ws.send(json.dumps(subscribe_msg))
                    
                    async for message in ws:
                        try:
                            data = json.loads(message)
                            if 'data' in data:
                                for ticker in data['data']:
                                    if 'last' in ticker and 'instId' in ticker:
                                        symbol = ticker['instId'].replace('-', '')  # BTC-USDT -> BTCUSDT
                                        price = float(ticker['last'])
                                        
                                        if symbol.endswith('USDT'):
                                            self.update_price('OKX', symbol, price)
                        except Exception as e:
                            logger.error(f"OKX parse error: {e}")
                            
            except Exception as e:
                logger.error(f"OKX connection error: {e}")
                await asyncio.sleep(5)
    
    # ==================== BYBIT ====================
    async def connect_bybit(self):
        """Подключение к Bybit WebSocket"""
        url = "wss://stream.bybit.com/v5/public/spot"
        
        while True:
            try:
                async with websockets.connect(url) as ws:
                    logger.info("Connected to Bybit")
                    self.connections['bybit'] = ws
                    
                    # Подписка на все тикеры
                    subscribe_msg = {
                        "op": "subscribe",
                        "args": ["tickers.BTCUSDT", "tickers.ETHUSDT"]  # Можно расширить
                    }
                    await ws.send(json.dumps(subscribe_msg))
                    
                    async for message in ws:
                        try:
                            data = json.loads(message)
                            if 'data' in data and 'topic' in data:
                                ticker = data['data']
                                if 'lastPrice' in ticker and 'symbol' in ticker:
                                    symbol = ticker['symbol']
                                    price = float(ticker['lastPrice'])
                                    
                                    if symbol.endswith('USDT'):
                                        self.update_price('Bybit', symbol, price)
                        except Exception as e:
                            logger.error(f"Bybit parse error: {e}")
                            
            except Exception as e:
                logger.error(f"Bybit connection error: {e}")
                await asyncio.sleep(5)
    
    # ==================== GATE.IO ====================
    async def connect_gateio(self):
        """Подключение к Gate.io WebSocket"""
        url = "wss://api.gateio.ws/ws/v4/"
        
        while True:
            try:
                async with websockets.connect(url) as ws:
                    logger.info("Connected to Gate.io")
                    self.connections['gateio'] = ws
                    
                    # Подписка на тикеры
                    subscribe_msg = {
                        "time": int(datetime.now().timestamp()),
                        "channel": "spot.tickers",
                        "event": "subscribe",
                        "payload": ["BTC_USDT", "ETH_USDT"]  # Можно расширить
                    }
                    await ws.send(json.dumps(subscribe_msg))
                    
                    async for message in ws:
                        try:
                            data = json.loads(message)
                            if 'result' in data and data.get('channel') == 'spot.tickers':
                                ticker = data['result']
                                if 'last' in ticker and 'currency_pair' in ticker:
                                    symbol = ticker['currency_pair'].replace('_', '')  # BTC_USDT -> BTCUSDT
                                    price = float(ticker['last'])
                                    
                                    if symbol.endswith('USDT'):
                                        self.update_price('Gate.io', symbol, price)
                        except Exception as e:
                            logger.error(f"Gate.io parse error: {e}")
                            
            except Exception as e:
                logger.error(f"Gate.io connection error: {e}")
                await asyncio.sleep(5)
    
    # ==================== MEXC ====================
    async def connect_mexc(self):
        """Подключение к MEXC WebSocket"""
        url = "wss://wbs.mexc.com/ws"
        
        while True:
            try:
                async with websockets.connect(url) as ws:
                    logger.info("Connected to MEXC")
                    self.connections['mexc'] = ws
                    
                    # Подписка на все мини-тикеры (аналогично Binance)
                    subscribe_msg = {
                        "method": "SUBSCRIPTION",
                        "params": ["spot@public.miniTickers.v3.api"]
                    }
                    await ws.send(json.dumps(subscribe_msg))
                    
                    async for message in ws:
                        try:
                            data = json.loads(message)
                            
                            # MEXC отправляет данные в поле 'd' (data)
                            if 'd' in data and isinstance(data['d'], dict):
                                deals = data['d'].get('deals', [])
                                for ticker in deals:
                                    if 'p' in ticker and 's' in ticker:
                                        symbol = ticker['s']  # BTCUSDT
                                        price = float(ticker['p'])
                                        
                                        # Фильтр USDT пар
                                        if symbol.endswith('USDT'):
                                            self.update_price('MEXC', symbol, price)
                        except Exception as e:
                            logger.error(f"MEXC parse error: {e}")
                            
            except Exception as e:
                logger.error(f"MEXC connection error: {e}")
                await asyncio.sleep(5)
