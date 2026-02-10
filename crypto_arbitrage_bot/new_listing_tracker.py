"""
Модуль для отслеживания новых листингов на биржах
"""
import asyncio
import logging
import json
from datetime import datetime, timedelta
from typing import Dict, Set
import aiohttp

logger = logging.getLogger(__name__)


class NewListingTracker:
    """Отслеживание новых листингов на биржах"""
    
    def __init__(self, days_back: int = 90):
        """
        Args:
            days_back: Сколько дней назад считать листинг "новым" (по умолчанию 90 дней для BingX стратегии)
        """
        self.days_back = days_back
        self.new_symbols: Set[str] = set()
        self.last_update = None
        
    async def fetch_bingx_new_listings(self) -> Set[str]:
        """Получить новые листинги с BingX (Master List)"""
        url = "https://open-api.bingx.com/openApi/spot/v1/common/symbols"
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json"
        }
        
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers) as response:
                    if response.status == 200:
                        text = await response.text()
                        data = json.loads(text)
                        
                        if data.get('code') == 0:
                            new_symbols = set()
                            cutoff_ms = int((datetime.now() - timedelta(days=self.days_back)).timestamp() * 1000)
                            
                            for symbol_info in data.get('data', {}).get('symbols', []):
                                symbol = symbol_info.get('symbol', '')
                                
                                # Фильтруем только USDT пары
                                if not symbol.endswith('-USDT'):
                                    continue
                                
                                # Приводим к формату без дефиса: BTC-USDT -> BTCUSDT
                                clean_symbol = symbol.replace('-', '')
                                
                                # Проверяем дату листинга
                                time_online = symbol_info.get('timeOnline', 0)
                                if time_online and time_online > cutoff_ms:
                                    new_symbols.add(clean_symbol)
                            
                            logger.info(f"BingX: Found {len(new_symbols)} new USDT pairs (last {self.days_back} days)")
                            return new_symbols
                        else:
                            logger.error(f"BingX API error: {data.get('msg')}")
                            
        except Exception as e:
            logger.error(f"Error fetching BingX listings: {e}")
        
        return set()

    async def fetch_binance_new_listings(self) -> Set[str]:
        """Получить новые листинги с Binance"""
        url = "https://api.binance.com/api/v3/exchangeInfo"
        
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    if response.status == 200:
                        data = await response.json()
                        new_symbols = set()
                        
                        for symbol_info in data.get('symbols', []):
                            symbol = symbol_info['symbol']
                            if symbol.endswith('USDT') and symbol_info['status'] == 'TRADING':
                                new_symbols.add(symbol)
                        
                        return new_symbols
        except Exception as e:
            logger.error(f"Error fetching Binance listings: {e}")
            return set()
    
    async def fetch_okx_new_listings(self) -> Set[str]:
        """Получить новые листинги с OKX"""
        url = "https://www.okx.com/api/v5/public/instruments?instType=SPOT"
        
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    if response.status == 200:
                        data = await response.json()
                        new_symbols = set()
                        
                        for inst in data.get('data', []):
                            inst_id = inst.get('instId', '')
                            if '-USDT' in inst_id:
                                symbol = inst_id.replace('-', '')
                                new_symbols.add(symbol)
                        
                        return new_symbols
        except Exception as e:
            logger.error(f"Error fetching OKX listings: {e}")
            return set()
    
    async def fetch_bybit_new_listings(self) -> Set[str]:
        """Получить новые листинги с Bybit"""
        url = "https://api.bybit.com/v5/market/instruments-info?category=spot"
        
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    if response.status == 200:
                        data = await response.json()
                        new_symbols = set()
                        
                        for inst in data.get('result', {}).get('list', []):
                            symbol = inst.get('symbol', '')
                            if symbol.endswith('USDT') and inst.get('status') == 'Trading':
                                new_symbols.add(symbol)
                        
                        return new_symbols
        except Exception as e:
            logger.error(f"Error fetching Bybit listings: {e}")
            return set()
    
    async def fetch_gateio_new_listings(self) -> Set[str]:
        """Получить новые листинги с Gate.io"""
        url = "https://api.gateio.ws/api/v4/spot/currency_pairs"
        
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    if response.status == 200:
                        data = await response.json()
                        new_symbols = set()
                        
                        for pair in data:
                            pair_id = pair.get('id', '')
                            if '_USDT' in pair_id and pair.get('trade_status') == 'tradable':
                                symbol = pair_id.replace('_', '')
                                new_symbols.add(symbol)
                        
                        return new_symbols
        except Exception as e:
            logger.error(f"Error fetching Gate.io listings: {e}")
            return set()
    
    async def fetch_mexc_new_listings(self) -> Set[str]:
        """Получить новые листинги с MEXC"""
        url = "https://api.mexc.com/api/v3/exchangeInfo"
        
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    if response.status == 200:
                        data = await response.json()
                        new_symbols = set()
                        
                        for symbol_info in data.get('symbols', []):
                            symbol = symbol_info.get('symbol', '')
                            if symbol.endswith('USDT') and symbol_info.get('status') == 'ENABLED':
                                new_symbols.add(symbol)
                        
                        return new_symbols
        except Exception as e:
            logger.error(f"Error fetching MEXC listings: {e}")
            return set()
    
    async def update_new_listings(self) -> Set[str]:
        """
        Обновить список новых листингов.
        Стратегия: Берем ВСЕ новые листинги с BingX (за последние days_back дней)
        и считаем их целевым списком.
        
        Returns:
            Множество символов новых листингов
        """
        logger.info(f"Updating new listings (Strategy: BingX last {self.days_back} days)...")
        
        # 1. Получаем мастер-список с BingX
        bingx_symbols = await self.fetch_bingx_new_listings()
        
        if not bingx_symbols:
            logger.warning("No symbols found on BingX or API failed. Keeping previous list if exists.")
            if self.new_symbols:
                return self.new_symbols
            return set()
            
        # 2. (Опционально) Можно проверить, какие из этих символов есть на других биржах,
        # но ExchangeManager и так будет пытаться подписаться только на существующие.
        # Поэтому просто используем список BingX как мастер-список.
        
        self.new_symbols = bingx_symbols
        self.last_update = datetime.now()
        
        logger.info(f"Target list updated: {len(self.new_symbols)} symbols from BingX")
        return self.new_symbols
    
    def is_new_listing(self, symbol: str) -> bool:
        """Проверить, является ли символ новым листингом"""
        return symbol in self.new_symbols
    
    def get_new_symbols(self) -> Set[str]:
        """Получить все новые символы"""
        return self.new_symbols.copy()
    
    async def start_periodic_update(self, interval_hours: int = 1):
        """
        Запустить периодическое обновление новых листингов
        Args:
            interval_hours: Интервал обновления в часах
        """
        while True:
            try:
                await self.update_new_listings()
                await asyncio.sleep(interval_hours * 3600)
            except Exception as e:
                logger.error(f"Error in periodic update: {e}")
                await asyncio.sleep(300)  # Подождать 5 минут при ошибке


# Пример использования
async def main():
    tracker = NewListingTracker(days_back=90)
    
    # Получить новые листинги
    new_symbols = await tracker.update_new_listings()
    
    print(f"Новых листингов найдено (BingX): {len(new_symbols)}")
    for symbol in sorted(list(new_symbols))[:10]:
        print(f"  - {symbol}")
    if len(new_symbols) > 10:
        print("  ...")


if __name__ == "__main__":
    asyncio.run(main())
