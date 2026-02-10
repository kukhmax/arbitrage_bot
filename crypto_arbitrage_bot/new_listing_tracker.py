"""
Модуль для отслеживания новых листингов на биржах
"""
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Dict, Set
import aiohttp

logger = logging.getLogger(__name__)


class NewListingTracker:
    """Отслеживание новых листингов на биржах"""
    
    def __init__(self, days_back: int = 7):
        """
        Args:
            days_back: Сколько дней назад считать листинг "новым"
        """
        self.days_back = days_back
        self.new_symbols: Set[str] = set()
        self.last_update = None
        
    async def fetch_binance_new_listings(self) -> Set[str]:
        """Получить новые листинги с Binance"""
        url = "https://api.binance.com/api/v3/exchangeInfo"
        
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    if response.status == 200:
                        data = await response.json()
                        
                        cutoff_date = datetime.now() - timedelta(days=self.days_back)
                        new_symbols = set()
                        
                        for symbol_info in data.get('symbols', []):
                            # Binance не предоставляет точную дату листинга через API
                            # Можно использовать другие признаки или внешние источники
                            symbol = symbol_info['symbol']
                            
                            # Фильтруем только USDT пары
                            if symbol.endswith('USDT') and symbol_info['status'] == 'TRADING':
                                # Здесь можно добавить дополнительную логику
                                # для определения новизны (например, через объем торгов)
                                new_symbols.add(symbol)
                        
                        logger.info(f"Binance: Found {len(new_symbols)} USDT pairs")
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
                            
                            # Конвертируем BTC-USDT в BTCUSDT
                            if '-USDT' in inst_id:
                                symbol = inst_id.replace('-', '')
                                
                                # Проверяем дату листинга
                                list_time = inst.get('listTime')
                                if list_time:
                                    list_date = datetime.fromtimestamp(int(list_time) / 1000)
                                    cutoff_date = datetime.now() - timedelta(days=self.days_back)
                                    
                                    if list_date >= cutoff_date:
                                        new_symbols.add(symbol)
                        
                        logger.info(f"OKX: Found {len(new_symbols)} new USDT pairs")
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
                            
                            if symbol.endswith('USDT'):
                                # Bybit предоставляет launchTime
                                launch_time = inst.get('launchTime')
                                if launch_time:
                                    launch_date = datetime.fromtimestamp(int(launch_time) / 1000)
                                    cutoff_date = datetime.now() - timedelta(days=self.days_back)
                                    
                                    if launch_date >= cutoff_date:
                                        new_symbols.add(symbol)
                        
                        logger.info(f"Bybit: Found {len(new_symbols)} new USDT pairs")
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
                            
                            # Конвертируем BTC_USDT в BTCUSDT
                            if '_USDT' in pair_id:
                                symbol = pair_id.replace('_', '')
                                
                                # Gate.io не всегда предоставляет дату листинга
                                # Используем статус торговли
                                if pair.get('trade_status') == 'tradable':
                                    new_symbols.add(symbol)
                        
                        logger.info(f"Gate.io: Found {len(new_symbols)} USDT pairs")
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
                            
                            # Фильтруем только USDT пары
                            if symbol.endswith('USDT') and symbol_info.get('status') == 'ENABLED':
                                # MEXC не предоставляет дату листинга через exchangeInfo
                                # Можно использовать другие признаки или внешние источники
                                new_symbols.add(symbol)
                        
                        logger.info(f"MEXC: Found {len(new_symbols)} USDT pairs")
                        return new_symbols
                        
        except Exception as e:
            logger.error(f"Error fetching MEXC listings: {e}")
            return set()
    
    async def update_new_listings(self) -> Set[str]:
        """
        Обновить список новых листингов со всех бирж
        
        Returns:
            Множество символов новых листингов
        """
        logger.info("Updating new listings...")
        
        # Параллельно запрашиваем все биржи
        results = await asyncio.gather(
            self.fetch_binance_new_listings(),
            self.fetch_okx_new_listings(),
            self.fetch_bybit_new_listings(),
            self.fetch_gateio_new_listings(),
            self.fetch_mexc_new_listings(),
            return_exceptions=True
        )
        
        # Объединяем результаты
        all_new_symbols = set()
        for result in results:
            if isinstance(result, set):
                all_new_symbols.update(result)
        
        self.new_symbols = all_new_symbols
        self.last_update = datetime.now()
        
        logger.info(f"Total unique new symbols: {len(all_new_symbols)}")
        return all_new_symbols
    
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
    tracker = NewListingTracker(days_back=7)
    
    # Получить новые листинги
    new_symbols = await tracker.update_new_listings()
    
    print(f"Новых листингов найдено: {len(new_symbols)}")
    for symbol in sorted(new_symbols):
        print(f"  - {symbol}")


if __name__ == "__main__":
    asyncio.run(main())
