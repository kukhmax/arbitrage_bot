"""
Примеры использования API бирж для продвинутых функций
"""
import asyncio
import aiohttp
from datetime import datetime, timedelta


class AdvancedExchangeFeatures:
    """Продвинутые функции работы с биржами"""
    
    @staticmethod
    async def get_24h_volume(symbol: str, exchange: str = "binance") -> float:
        """
        Получить объем торгов за 24 часа
        
        Args:
            symbol: Торговая пара (например, BTCUSDT)
            exchange: Биржа (binance, okx, bybit, gateio)
            
        Returns:
            Объем торгов в USDT
        """
        if exchange == "binance":
            url = f"https://api.binance.com/api/v3/ticker/24hr?symbol={symbol}"
            
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    if response.status == 200:
                        data = await response.json()
                        return float(data.get('quoteVolume', 0))
        
        elif exchange == "okx":
            # OKX формат: BTC-USDT
            okx_symbol = symbol.replace('USDT', '-USDT')
            url = f"https://www.okx.com/api/v5/market/ticker?instId={okx_symbol}"
            
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    if response.status == 200:
                        data = await response.json()
                        if data.get('data'):
                            # volCcy24h - объем в валюте котировки (USDT)
                            return float(data['data'][0].get('volCcy24h', 0))
        
        return 0.0
    
    @staticmethod
    async def get_orderbook_depth(symbol: str, exchange: str = "binance", limit: int = 20):
        """
        Получить глубину стакана заявок
        
        Args:
            symbol: Торговая пара
            exchange: Биржа
            limit: Количество уровней цен
            
        Returns:
            Dict с bids и asks
        """
        if exchange == "binance":
            url = f"https://api.binance.com/api/v3/depth?symbol={symbol}&limit={limit}"
            
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    if response.status == 200:
                        data = await response.json()
                        return {
                            'bids': [(float(p), float(q)) for p, q in data.get('bids', [])],
                            'asks': [(float(p), float(q)) for p, q in data.get('asks', [])]
                        }
        
        return {'bids': [], 'asks': []}
    
    @staticmethod
    async def calculate_slippage(symbol: str, exchange: str, amount_usdt: float):
        """
        Рассчитать проскальзывание для заданного объема
        
        Args:
            symbol: Торговая пара
            exchange: Биржа
            amount_usdt: Объем сделки в USDT
            
        Returns:
            Dict с информацией о проскальзывании
        """
        orderbook = await AdvancedExchangeFeatures.get_orderbook_depth(
            symbol, exchange, limit=100
        )
        
        if not orderbook['bids'] or not orderbook['asks']:
            return None
        
        # Расчет для покупки (asks)
        best_ask = orderbook['asks'][0][0]
        total_cost = 0
        total_qty = 0
        
        for price, qty in orderbook['asks']:
            if total_cost >= amount_usdt:
                break
            cost = price * qty
            total_cost += cost
            total_qty += qty
        
        avg_buy_price = total_cost / total_qty if total_qty > 0 else 0
        buy_slippage = ((avg_buy_price - best_ask) / best_ask) * 100
        
        # Расчет для продажи (bids)
        best_bid = orderbook['bids'][0][0]
        total_received = 0
        total_qty = 0
        
        for price, qty in orderbook['bids']:
            if total_received >= amount_usdt:
                break
            received = price * qty
            total_received += received
            total_qty += qty
        
        avg_sell_price = total_received / total_qty if total_qty > 0 else 0
        sell_slippage = ((best_bid - avg_sell_price) / best_bid) * 100
        
        return {
            'best_bid': best_bid,
            'best_ask': best_ask,
            'spread': ((best_ask - best_bid) / best_bid) * 100,
            'avg_buy_price': avg_buy_price,
            'avg_sell_price': avg_sell_price,
            'buy_slippage_percent': buy_slippage,
            'sell_slippage_percent': sell_slippage,
        }
    
    @staticmethod
    async def get_listing_date(symbol: str, exchange: str = "okx"):
        """
        Получить дату листинга (работает для OKX и Bybit)
        
        Args:
            symbol: Торговая пара
            exchange: Биржа
            
        Returns:
            datetime объект или None
        """
        if exchange == "okx":
            okx_symbol = symbol.replace('USDT', '-USDT')
            url = f"https://www.okx.com/api/v5/public/instruments?instType=SPOT&instId={okx_symbol}"
            
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    if response.status == 200:
                        data = await response.json()
                        if data.get('data'):
                            list_time = data['data'][0].get('listTime')
                            if list_time:
                                return datetime.fromtimestamp(int(list_time) / 1000)
        
        elif exchange == "bybit":
            url = f"https://api.bybit.com/v5/market/instruments-info?category=spot&symbol={symbol}"
            
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    if response.status == 200:
                        data = await response.json()
                        result = data.get('result', {}).get('list', [])
                        if result:
                            launch_time = result[0].get('launchTime')
                            if launch_time:
                                return datetime.fromtimestamp(int(launch_time) / 1000)
        
        return None
    
    @staticmethod
    async def get_exchange_fees(exchange: str) -> dict:
        """
        Получить информацию о комиссиях биржи
        
        Returns:
            Dict с информацией о комиссиях
        """
        fees = {
            'binance': {
                'maker': 0.1,  # 0.1%
                'taker': 0.1,  # 0.1%
                'withdrawal': 'varies'  # Зависит от монеты
            },
            'okx': {
                'maker': 0.08,  # 0.08%
                'taker': 0.1,   # 0.1%
                'withdrawal': 'varies'
            },
            'bybit': {
                'maker': 0.1,   # 0.1%
                'taker': 0.1,   # 0.1%
                'withdrawal': 'varies'
            },
            'gateio': {
                'maker': 0.2,   # 0.2%
                'taker': 0.2,   # 0.2%
                'withdrawal': 'varies'
            },
            'mexc': {
                'maker': 0.0,   # 0.0% (MEXC часто имеет 0% maker fee)
                'taker': 0.1,   # 0.1%
                'withdrawal': 'varies'
            }
        }
        
        return fees.get(exchange.lower(), {})
    
    @staticmethod
    def calculate_net_profit(
        buy_price: float,
        sell_price: float,
        buy_exchange: str,
        sell_exchange: str,
        amount_usdt: float = 1000
    ) -> dict:
        """
        Рассчитать чистую прибыль с учетом комиссий
        
        Args:
            buy_price: Цена покупки
            sell_price: Цена продажи
            buy_exchange: Биржа для покупки
            sell_exchange: Биржа для продажи
            amount_usdt: Сумма инвестиций в USDT
            
        Returns:
            Dict с детальным расчетом прибыли
        """
        # Получаем комиссии
        buy_fees = AdvancedExchangeFeatures.get_exchange_fees(buy_exchange)
        sell_fees = AdvancedExchangeFeatures.get_exchange_fees(sell_exchange)
        
        # Покупка
        buy_fee_percent = buy_fees.get('taker', 0.1) / 100
        qty = amount_usdt / buy_price
        buy_fee = amount_usdt * buy_fee_percent
        total_cost = amount_usdt + buy_fee
        
        # Продажа
        sell_fee_percent = sell_fees.get('taker', 0.1) / 100
        gross_revenue = qty * sell_price
        sell_fee = gross_revenue * sell_fee_percent
        net_revenue = gross_revenue - sell_fee
        
        # Прибыль
        gross_profit = gross_revenue - amount_usdt
        net_profit = net_revenue - total_cost
        net_profit_percent = (net_profit / total_cost) * 100
        
        return {
            'amount_usdt': amount_usdt,
            'quantity': qty,
            'buy_price': buy_price,
            'sell_price': sell_price,
            'buy_fee': buy_fee,
            'sell_fee': sell_fee,
            'total_fees': buy_fee + sell_fee,
            'gross_profit': gross_profit,
            'net_profit': net_profit,
            'net_profit_percent': net_profit_percent,
            'breakeven_spread': (buy_fee_percent + sell_fee_percent) * 100
        }


# Пример использования
async def example_usage():
    """Примеры использования продвинутых функций"""
    
    symbol = "BTCUSDT"
    
    # 1. Получить объем торгов
    volume = await AdvancedExchangeFeatures.get_24h_volume(symbol, "binance")
    print(f"Объем торгов {symbol} за 24ч: ${volume:,.2f}")
    
    # 2. Получить глубину стакана
    orderbook = await AdvancedExchangeFeatures.get_orderbook_depth(symbol, "binance", limit=10)
    print(f"\nЛучшая цена покупки: ${orderbook['bids'][0][0]:,.2f}")
    print(f"Лучшая цена продажи: ${orderbook['asks'][0][0]:,.2f}")
    
    # 3. Рассчитать проскальзывание для сделки $10,000
    slippage = await AdvancedExchangeFeatures.calculate_slippage(symbol, "binance", 10000)
    if slippage:
        print(f"\nПроскальзывание для $10,000:")
        print(f"  Покупка: {slippage['buy_slippage_percent']:.3f}%")
        print(f"  Продажа: {slippage['sell_slippage_percent']:.3f}%")
        print(f"  Спред: {slippage['spread']:.3f}%")
    
    # 4. Рассчитать чистую прибыль
    profit = AdvancedExchangeFeatures.calculate_net_profit(
        buy_price=43250.50,
        sell_price=43790.80,
        buy_exchange="binance",
        sell_exchange="okx",
        amount_usdt=1000
    )
    print(f"\nРасчет прибыли для арбитража:")
    print(f"  Валовая прибыль: ${profit['gross_profit']:.2f}")
    print(f"  Комиссии: ${profit['total_fees']:.2f}")
    print(f"  Чистая прибыль: ${profit['net_profit']:.2f} ({profit['net_profit_percent']:.2f}%)")
    print(f"  Минимальный спред для безубыточности: {profit['breakeven_spread']:.2f}%")


if __name__ == "__main__":
    asyncio.run(example_usage())
