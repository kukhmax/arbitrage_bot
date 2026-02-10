import asyncio
import logging
import ccxt.async_support as ccxt
from datetime import datetime, timedelta
from typing import List, Set

logger = logging.getLogger(__name__)

class NewListingTracker:
    def __init__(self, days_back=90):
        self.days_back = days_back
        self.new_symbols = set()
        self.last_update = None
        
    async def get_new_futures_listings(self):
        """
        Получает список новых фьючерсов на MEXC (USDT-M),
        добавленных за последние self.days_back дней.
        """
        mexc = ccxt.mexc()
        new_listings = set()
        
        try:
            # Получаем все рынки
            markets = await mexc.load_markets()
            
            cutoff_date = datetime.now() - timedelta(days=self.days_back)
            cutoff_ts = cutoff_date.timestamp() * 1000  # ms
            
            for symbol, market in markets.items():
                # Фильтруем только USDT-M фьючерсы (swap)
                if not (market.get('swap') and market.get('quote') == 'USDT'):
                    continue
                
                # Получаем время листинга из raw info
                # MEXC возвращает createTime в миллисекундах
                info = market.get('info', {})
                create_time = info.get('createTime')
                
                if create_time:
                    try:
                        listing_ts = float(create_time)
                        if listing_ts >= cutoff_ts:
                            base = market.get('base')
                            if base:
                                new_listings.add(base)
                    except (ValueError, TypeError):
                        continue
                        
            logger.info(f"Found {len(new_listings)} new USDT futures on MEXC (last {self.days_back} days)")
            
            # The original update_new_listings handled setting self.new_symbols and self.last_update
            # This method should just return the listings found.
            return new_listings
            
        except Exception as e:
            logger.error(f"Error fetching MEXC listings: {e}")
            return set()
        finally:
            await mexc.close()

    async def update_new_listings(self):
        """Обновляет и возвращает список новых монет"""
        logger.info(f"Updating new listings (Source: MEXC Futures, Last {self.days_back} days)...")
        listings = await self.get_new_futures_listings()
        
        if listings:
            self.new_symbols = set(listings)
            self.last_update = datetime.now()
            logger.info(f"MEXC Futures: Found {len(self.new_symbols)} new tokens")
            return self.new_symbols
        
        return set()

    def get_new_symbols(self) -> Set[str]:
        """Возвращает текущий список новых монет"""
        return self.new_symbols
