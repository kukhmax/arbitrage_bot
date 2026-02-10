import asyncio
import ccxt.async_support as ccxt
from datetime import datetime, timedelta

async def main():
    mexc = ccxt.mexc()
    try:
        markets = await mexc.load_markets()
        print(f"Total markets: {len(markets)}")
        
        swap_usdt = [
            (s, m) for s, m in markets.items() 
            if m.get('swap') and m.get('quote') == 'USDT'
        ]
        print(f"Swap/USDT markets: {len(swap_usdt)}")
        
        days_90_ms = (datetime.now() - timedelta(days=90)).timestamp() * 1000
        print(f"Cutoff timestamp: {days_90_ms}")
        
        new_count = 0
        for s, m in swap_usdt:
            info = m.get('info', {})
            ct = info.get('createTime')
            if ct:
                try:
                    ts = float(ct)
                    if ts >= days_90_ms:
                        new_count += 1
                        print(f"New: {s} -> {datetime.fromtimestamp(ts/1000)}")
                except:
                    pass
            else:
                # Print one example of missing createTime
                if new_count == 0:
                     print(f"Missing createTime for {s}: {info.keys()}")
                     
        print(f"Total new listings found: {new_count}")

    finally:
        await mexc.close()

if __name__ == "__main__":
    asyncio.run(main())
