import aiohttp
import asyncio
import json
from datetime import datetime

async def check_bingx_listings():
    # Attempt V1 endpoint first
    url = "https://open-api.bingx.com/openApi/spot/v1/common/symbols"
    
    print(f"Fetching from {url}...")
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json"
    }
    
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers) as response:
                print(f"Status: {response.status}")
                text = await response.text()
                
                try:
                    data = json.loads(text)
                    if data.get('code') == 0:
                        symbols = data.get('data', {}).get('symbols', [])
                        print(f"Total symbols found: {len(symbols)}")
                        
                        if symbols:
                            # Inspect first symbol
                            print("\nSample Symbol Data:")
                            s = symbols[0]
                            print(json.dumps(s, indent=2))
                            
                            # Check keys
                            keys = s.keys()
                            print(f"\nAvailable keys: {list(keys)}")
                            
                    else:
                        print(f"API Error Code: {data.get('code')}")
                        print(f"Message: {data.get('msg')}")
                except json.JSONDecodeError:
                    print(f"Failed to decode JSON. Response preview: {text[:200]}")

    except Exception as e:
        print(f"Error: {e}")

if __name__ == "__main__":
    asyncio.run(check_bingx_listings())
