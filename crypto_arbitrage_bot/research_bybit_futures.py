import asyncio
import ccxt.async_support as ccxt
import logging
from datetime import datetime, timedelta

async def main():
    bybit = ccxt.bybit()
    try:
        print("Fetching Bybit markets...")
        markets = await bybit.load_markets()
        
        print(f"Total markets: {len(markets)}")
        
        # Filter for Linear Futures (USDT Swaps)
        futures = [
            symbol for symbol, market in markets.items() 
            if market.get('linear') and market.get('quote') == 'USDT'
        ]
        print(f"Linear USDT Futures: {len(futures)}")
        
        # Inspect a sample market structure to find launch time
        sample_symbol = futures[0]
        print(f"\nSample market info for {sample_symbol}:")
        market_info = markets[sample_symbol]
        # print(market_info) 
        
        # Check raw info for launch time (Bybit V5)
        # Usually in 'info' -> 'launchTime' or similar
        raw_info = market_info.get('info', {})
        print(f"Raw info keys: {raw_info.keys()}")
        
        launch_time = raw_info.get('launchTime') or raw_info.get('listingTime')
        print(f"Launch Time found: {launch_time}")
        
        # Try to find recent listings
        three_months_ago_ms = (datetime.now() - timedelta(days=90)).timestamp() * 1000
        
        recent_listings = []
        for symbol in futures:
            market = markets[symbol]
            info = market.get('info', {})
            # Bybit V5 field is often 'launchTime' (ms string)
            l_time = info.get('launchTime')
            if l_time and float(l_time) > three_months_ago_ms:
                recent_listings.append({
                    'symbol': symbol,
                    'launch_date': datetime.fromtimestamp(float(l_time)/1000).strftime('%Y-%m-%d')
                })
        
        print(f"\nFound {len(recent_listings)} listings in last 90 days:")
        for item in recent_listings[:10]:
            print(f"{item['symbol']} ({item['launch_date']})")
            
    finally:
        await bybit.close()

if __name__ == "__main__":
    asyncio.run(main())
