import asyncio
import ccxt.async_support as ccxt
import logging
from datetime import datetime, timedelta

async def main():
    mexc = ccxt.mexc()
    try:
        print("Fetching MEXC markets...")
        markets = await mexc.load_markets()
        
        print(f"Total markets: {len(markets)}")
        
        # Filter for Linear Futures (USDT Swaps)
        # MEXC often separates swap markets. In ccxt they might be under 'swap' type.
        futures = [
            symbol for symbol, market in markets.items() 
            if market.get('swap') and market.get('quote') == 'USDT'
        ]
        print(f"Linear USDT Futures: {len(futures)}")
        
        if not futures:
            print("No swap markets found with standard filter. Checking raw info...")
            # Inspect first market to see structure
            first_key = list(markets.keys())[0]
            print(f"Sample market: {markets[first_key]}")
            return

        # Inspect a sample market structure to find launch time
        sample_symbol = futures[0]
        print(f"\nSample market info for {sample_symbol}:")
        market_info = markets[sample_symbol]
        
        # Check raw info for launch time
        raw_info = market_info.get('info', {})
        print(f"Raw info keys: {raw_info.keys()}")
        print(f"Raw info: {raw_info}")
        
        # Try to find recent listings
        # MEXC might use 'createTime', 'listingTime', etc.
        
    finally:
        await mexc.close()

if __name__ == "__main__":
    asyncio.run(main())
