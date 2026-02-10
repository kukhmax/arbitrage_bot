import asyncio
import logging
import ccxt.async_support as ccxt
from typing import Dict, Set, Optional

logger = logging.getLogger(__name__)

class ExchangeManager:
    """
    Менеджер подключений к биржам через CCXT (Polling).
    Поддерживает: Gate, KuCoin, Bitget, MEXC, OKX, BingX, HTX, BitMart + Binance, Bybit.
    """
    
    def __init__(self):
        self.prices: Dict[str, Dict[str, float]] = {}  # {symbol: {exchange: price}}
        self.target_symbols: Set[str] = set()
        self.exchanges: Dict[str, ccxt.Exchange] = {}
        self.is_running = False
        
        # Список поддерживаемых бирж (ID из ccxt)
        self.exchange_ids = [
            'binance', 'bybit', 'okx', 'gate', 'mexc',
            'kucoin', 'bitget', 'bingx', 'htx', 'bitmart'
        ]

    async def _init_exchanges(self):
        """Инициализация инстансов CCXT"""
        for ex_id in self.exchange_ids:
            if ex_id not in self.exchanges:
                try:
                    exchange_class = getattr(ccxt, ex_id)
                    self.exchanges[ex_id] = exchange_class({
                        'options': {'defaultType': 'swap'}, # Futures/Swap focus
                        'enableRateLimit': True
                    })
                    # logger.info(f"Initialized {ex_id}")
                except Exception as e:
                    logger.error(f"Failed to init {ex_id}: {e}")

    async def start(self, target_symbols: Optional[Set[str]] = None):
        """Запуск мониторинга (Polling Loop)"""
        await self._init_exchanges()
        
        if target_symbols:
            self.target_symbols = target_symbols
        
        self.is_running = True
        logger.info(f"Starting CCXT polling for {len(self.target_symbols)} symbols on {len(self.exchanges)} exchanges...")
        
        while self.is_running:
            try:
                tasks = []
                for name, exchange in self.exchanges.items():
                    tasks.append(self._fetch_exchange_prices(name, exchange))
                
                await asyncio.gather(*tasks)
                await asyncio.sleep(2) # Polling interval
                
            except Exception as e:
                logger.error(f"Global polling error: {e}")
                await asyncio.sleep(5)

    async def _fetch_exchange_prices(self, name: str, exchange: ccxt.Exchange):
        """Получение цен с одной биржи"""
        try:
            # Преобразуем символы в формат CCXT (BASE/USDT:USDT)
            # Для простоты запрашиваем все тикеры и фильтруем, 
            # так как многие биржи не поддерживают фильтрацию в fetch_tickers для списка
            tickers = await exchange.fetch_tickers()
            
            for symbol, ticker in tickers.items():
                # Проверяем, является ли тикер Perpetual Swap USDT
                # Формат символа в ccxt обычно 'BTC/USDT:USDT'
                base = symbol.split('/')[0] if '/' in symbol else symbol
                
                if base in self.target_symbols and ticker['last']:
                    if symbol not in self.prices: # Use generic base symbol as key
                        self.prices[base] = {}
                    self.prices[base][name] = float(ticker['last'])
                    
        except Exception as e:
            # logger.debug(f"Error fetching from {name}: {e}")
            pass

    async def stop(self):
        """Остановка"""
        self.is_running = False
        for ex in self.exchanges.values():
            await ex.close()

    def get_all_prices(self) -> Dict[str, Dict[str, float]]:
        return self.prices.copy()

    def update_target_symbols(self, new_symbols: Set[str]):
        self.target_symbols = new_symbols
        # Очистка старых цен
        self.prices = {k: v for k, v in self.prices.items() if k in new_symbols}
        logger.info(f"Updated target symbols: {len(self.target_symbols)}")
