"""
Модуль для работы с базой данных SQLite
Обеспечивает сохранение истории арбитражных возможностей для последующего анализа.
"""
import sqlite3
import logging
from datetime import datetime
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

class DatabaseManager:
    """Менеджер базы данных для хранения истории арбитража"""
    
    def __init__(self, db_name: str = "arbitrage.db"):
        """
        Инициализация менеджера БД
        
        Args:
            db_name: Имя файла базы данных (по умолчанию 'arbitrage.db')
        """
        self.db_name = db_name
        
    def init_db(self):
        """
        Создание необходимых таблиц, если они не существуют.
        Структура таблицы arbitrage_events:
        - id: Уникальный идентификатор
        - symbol: Торговая пара (например, BTCUSDT)
        - buy_exchange: Биржа покупки
        - sell_exchange: Биржа продажи
        - buy_price: Цена покупки
        - sell_price: Цена продажи
        - spread_percent: Грязный спред в %
        - net_profit_percent: Чистая прибыль в % (с учетом комиссий)
        - timestamp: Время события
        """
        try:
            with sqlite3.connect(self.db_name) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS arbitrage_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        symbol TEXT NOT NULL,
                        buy_exchange TEXT NOT NULL,
                        sell_exchange TEXT NOT NULL,
                        buy_price REAL NOT NULL,
                        sell_price REAL NOT NULL,
                        spread_percent REAL NOT NULL,
                        net_profit_percent REAL NOT NULL,
                        timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                conn.commit()
                logger.info(f"Database initialized: {self.db_name}")
        except Exception as e:
            logger.error(f"Error initializing database: {e}")

    def save_opportunity(self, opportunity: Dict):
        """
        Сохранение информации об арбитражной возможности
        
        Args:
            opportunity: Словарь с данными об арбитраже
        """
        try:
            with sqlite3.connect(self.db_name) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    INSERT INTO arbitrage_events (
                        symbol, buy_exchange, sell_exchange, 
                        buy_price, sell_price, spread_percent, 
                        net_profit_percent, timestamp
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    opportunity['symbol'],
                    opportunity['buy_exchange'],
                    opportunity['sell_exchange'],
                    opportunity['buy_price'],
                    opportunity['sell_price'],
                    opportunity['spread_percent'],
                    opportunity.get('net_profit_percent', 0.0),
                    datetime.now()
                ))
                conn.commit()
                # logger.debug(f"Saved opportunity for {opportunity['symbol']} to DB")
        except Exception as e:
            logger.error(f"Error saving opportunity to DB: {e}")

    def get_recent_opportunities(self, limit: int = 10) -> List[Dict]:
        """
        Получение последних записей об арбитраже
        
        Args:
            limit: Максимальное количество записей
            
        Returns:
            Список словарей с данными
        """
        try:
            with sqlite3.connect(self.db_name) as conn:
                conn.row_factory = sqlite3.Row  # Для доступа к полям по имени
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT * FROM arbitrage_events 
                    ORDER BY timestamp DESC 
                    LIMIT ?
                """, (limit,))
                
                rows = cursor.fetchall()
                return [dict(row) for row in rows]
        except Exception as e:
            logger.error(f"Error fetching recent opportunities: {e}")
            return []

    def get_stats(self) -> Dict:
        """
        Получение общей статистики из БД
        
        Returns:
            Словарь со статистикой (всего записей, топ по спреду и т.д.)
        """
        stats = {}
        try:
            with sqlite3.connect(self.db_name) as conn:
                cursor = conn.cursor()
                
                # Общее количество
                cursor.execute("SELECT COUNT(*) FROM arbitrage_events")
                stats['total_events'] = cursor.fetchone()[0]
                
                # Максимальный спред
                cursor.execute("SELECT MAX(net_profit_percent) FROM arbitrage_events")
                stats['max_profit'] = cursor.fetchone()[0] or 0.0
                
                # Самая популярная пара
                cursor.execute("""
                    SELECT symbol, COUNT(*) as count 
                    FROM arbitrage_events 
                    GROUP BY symbol 
                    ORDER BY count DESC 
                    LIMIT 1
                """)
                top_pair = cursor.fetchone()
                stats['top_pair'] = top_pair[0] if top_pair else "N/A"
                
        except Exception as e:
            logger.error(f"Error getting DB stats: {e}")
            
        return stats
