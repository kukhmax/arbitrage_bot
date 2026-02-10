"""
Детектор арбитражных возможностей
"""
import logging
from typing import Dict, List, Optional
from datetime import datetime

from config import DEFAULT_TRADING_FEE

logger = logging.getLogger(__name__)


class ArbitrageDetector:
    """Поиск арбитражных возможностей между биржами"""
    
    def __init__(self, threshold: float = 0.7):
        """
        Args:
            threshold: Минимальный процент расхождения для срабатывания (по умолчанию 0.7%)
        """
        self.threshold = threshold
        self.last_alerts = {}  # Для предотвращения спама {symbol: timestamp}
        self.alert_cooldown = 60  # Секунды между повторными уведомлениями
        self.trading_fee = DEFAULT_TRADING_FEE  # Комиссия биржи (0.1%)
    
    def find_opportunities(self, prices: Dict[str, Dict[str, float]]) -> List[Dict]:
        """
        Поиск арбитражных возможностей
        
        Args:
            prices: {symbol: {exchange: price}}
            
        Returns:
            Список возможностей арбитража
        """
        opportunities = []
        
        for symbol, exchange_prices in prices.items():
            if len(exchange_prices) < 2:
                continue  # Нужно минимум 2 биржи для сравнения
            
            # Проверяем все пары бирж
            opportunity = self._check_symbol_arbitrage(symbol, exchange_prices)
            
            if opportunity and self._should_alert(symbol):
                opportunities.append(opportunity)
                self.last_alerts[symbol] = datetime.now()
        
        return opportunities
    
    def _check_symbol_arbitrage(
        self, 
        symbol: str, 
        exchange_prices: Dict[str, float]
    ) -> Optional[Dict]:
        """
        Проверка арбитража для одного символа
        
        Args:
            symbol: Торговая пара (например, BTCUSDT)
            exchange_prices: {exchange: price}
            
        Returns:
            Информация об арбитраже или None
        """
        if not exchange_prices:
            return None
        
        # Находим минимальную и максимальную цены
        min_exchange = min(exchange_prices, key=exchange_prices.get)
        max_exchange = max(exchange_prices, key=exchange_prices.get)
        
        min_price = exchange_prices[min_exchange]
        max_price = exchange_prices[max_exchange]
        
        # Вычисляем грязный спред (без учета комиссий)
        gross_spread_percent = ((max_price - min_price) / min_price) * 100
        
        # Вычисляем чистую прибыль (с учетом комиссий)
        # Комиссия берется дважды: при покупке и при продаже
        # Пример: 0.1% * 2 = 0.2%
        total_fees_percent = self.trading_fee * 2
        net_profit_percent = gross_spread_percent - total_fees_percent
        
        # Проверяем, превышает ли чистая прибыль порог
        if net_profit_percent >= self.threshold:
            return {
                'symbol': symbol,
                'buy_exchange': min_exchange,
                'sell_exchange': max_exchange,
                'buy_price': min_price,
                'sell_price': max_price,
                'spread_percent': gross_spread_percent,  # Грязный спред
                'net_profit_percent': net_profit_percent, # Чистая прибыль
                'spread_amount': max_price - min_price,
                'timestamp': datetime.now().isoformat()
            }
        
        return None
    
    def _should_alert(self, symbol: str) -> bool:
        """
        Проверка, нужно ли отправлять уведомление
        (с учетом cooldown для предотвращения спама)
        """
        if symbol not in self.last_alerts:
            return True
        
        last_alert_time = self.last_alerts[symbol]
        elapsed = (datetime.now() - last_alert_time).total_seconds()
        
        return elapsed >= self.alert_cooldown
    
    def get_statistics(self, prices: Dict[str, Dict[str, float]]) -> Dict:
        """
        Получить статистику по всем символам
        
        Returns:
            Статистика расхождений цен
        """
        stats = []
        
        for symbol, exchange_prices in prices.items():
            if len(exchange_prices) < 2:
                continue
            
            min_price = min(exchange_prices.values())
            max_price = max(exchange_prices.values())
            avg_price = sum(exchange_prices.values()) / len(exchange_prices)
            
            # Считаем и грязный спред, и чистую прибыль
            gross_spread_percent = ((max_price - min_price) / min_price) * 100
            total_fees_percent = self.trading_fee * 2
            net_profit_percent = gross_spread_percent - total_fees_percent
            
            stats.append({
                'symbol': symbol,
                'exchanges_count': len(exchange_prices),
                'min_price': min_price,
                'max_price': max_price,
                'avg_price': avg_price,
                'spread_percent': gross_spread_percent,
                'net_profit_percent': net_profit_percent,
                'exchanges': list(exchange_prices.keys())
            })
        
        # Сортируем по чистой прибыли
        stats.sort(key=lambda x: x['net_profit_percent'], reverse=True)
        
        return {
            'total_symbols': len(stats),
            'top_spreads': stats[:10],  # Топ 10 расхождений
            'opportunities_count': sum(1 for s in stats if s['net_profit_percent'] >= self.threshold)
        }
