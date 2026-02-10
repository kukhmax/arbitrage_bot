import asyncio
import logging
import ccxt.async_support as ccxt
import pandas as pd
from datetime import datetime, timedelta
from typing import List, Dict, Optional

logger = logging.getLogger(__name__)

class HistoricalValidator:
    """
    Валидатор арбитражных возможностей на исторических данных.
    Проверяет, было ли расхождение > X% за последние Y часов.
    """
    def __init__(self, threshold: float = 0.4, hours: int = 48):
        self.threshold = threshold
        self.hours = hours
        # Map of exchange names to ccxt instances
        self.exchanges = {} 

    async def _get_exchange(self, exchange_id: str):
        """Lazy initialization of exchange instances"""
        if exchange_id not in self.exchanges:
            try:
                exchange_class = getattr(ccxt, exchange_id)
                self.exchanges[exchange_id] = exchange_class()
            except AttributeError:
                logger.error(f"Exchange {exchange_id} not found in ccxt")
                return None
        return self.exchanges[exchange_id]

    async def fetch_candles(self, exchange_id: str, symbol: str, limit: int = 100) -> pd.DataFrame:
        """Fetch OHLCV data and return as DataFrame"""
        exchange = await self._get_exchange(exchange_id)
        if not exchange:
            return pd.DataFrame()

        try:
            # Construct symbol based on exchange market structure if needed
            # For simplicity assuming standard 'BASE/USDT:USDT' or 'BASE/USDT'
            # Need to check available markets for the exchange first
            # But loading markets every time is slow.
            # We will try standard 'BASE/USDT' for futures usually 'BASE/USDT:USDT' in ccxt.
            
            # Simple heuristic: try to find the swap market
            # This is expensive. For optimization, we should load markets once in a real robust system.
            # For this MVP validator, we might try a direct fetch if we know the symbol format.
            
            # CCXT Unified: 'BTC/USDT:USDT' for linear swap
            unified_symbol = f"{symbol}/USDT:USDT"
            
            # Verify market exists (lightweight check if possible, or just catch error)
            # await exchange.load_markets() # Warning: Heavy
            
            timeframe = '1h'
            since = exchange.milliseconds() - (self.hours * 3600 * 1000)
            
            candles = await exchange.fetch_ohlcv(unified_symbol, timeframe, since, limit)
            
            if not candles:
                return pd.DataFrame()
                
            df = pd.DataFrame(candles, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
            df['timestamp'] = pd.to_datetime(df['timestamp'], unit='ms')
            df.set_index('timestamp', inplace=True)
            return df
            
        except Exception as e:
            # logger.debug(f"Error fetching {symbol} on {exchange_id}: {e}")
            return pd.DataFrame()

    async def validate_pair(self, symbol: str, source_exchange: str = 'mexc') -> bool:
        """
        Проверяет, был ли спред > threshold хотя бы раз за период.
        Сравнивает source_exchange (MEXC) со всеми остальными.
        """
        logger.info(f"Validating {symbol} history...")
        
        # Получаем данные с MEXC
        source_df = await self.fetch_candles(source_exchange, symbol)
        if source_df.empty:
            logger.warning(f"No history for {symbol} on {source_exchange}")
            return False

        # Список бирж для проверки (кроме source)
        targets = ['gate', 'bybit', 'okx', 'bingx', 'bitget', 'kucoin', 'htx', 'binance', 'bitmart']
        
        valid = False
        
        for target in targets:
            target_df = await self.fetch_candles(target, symbol)
            if target_df.empty:
                continue
                
            # Align dataframes
            # Inner join on index (time)
            merged = source_df[['close']].join(target_df[['close']], lsuffix='_src', rsuffix='_tgt', how='inner')
            
            if merged.empty:
                continue
                
            # Calculate spread
            # Spread % = abs(price1 - price2) / max(price1, price2) * 100
            merged['spread'] = abs(merged['close_src'] - merged['close_tgt']) / merged[['close_src', 'close_tgt']].max(axis=1) * 100
            
            max_spread = merged['spread'].max()
            
            if max_spread > self.threshold:
                logger.info(f"✅ Validated {symbol}: Max spread {max_spread:.2f}% with {target}")
                valid = True
                break # Found at least one valid pair
        
        return valid

    async def close_all(self):
        for ex in self.exchanges.values():
            await ex.close()
