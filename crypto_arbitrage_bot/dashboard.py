"""
Модуль Веб-дашборда (FastAPI)
Обеспечивает веб-интерфейс для просмотра статистики и истории арбитража.
"""
import logging
from fastapi import FastAPI, Request
from fastapi.templating import Jinja2Templates
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
import uvicorn
import asyncio
from database import DatabaseManager

# Настройка логирования для дашборда
logger = logging.getLogger("dashboard")

app = FastAPI(title="Arbitrage Bot Dashboard")
templates = Jinja2Templates(directory="templates")
db = DatabaseManager()

@app.get("/", response_class=HTMLResponse)
async def read_root(request: Request):
    """Главная страница дашборда"""
    return templates.TemplateResponse("index.html", {"request": request})

@app.get("/api/stats")
async def get_stats():
    """API endpoint для получения общей статистики"""
    return db.get_stats()

@app.get("/api/history")
async def get_history(limit: int = 50):
    """API endpoint для получения истории"""
    return db.get_recent_opportunities(limit)

def run_dashboard(host: str = "0.0.0.0", port: int = 8000):
    """Функция запуска сервера uvicorn"""
    try:
        logger.info(f"Starting dashboard on http://{host}:{port}")
        uvicorn.run(app, host=host, port=port, log_level="warning")
    except Exception as e:
        logger.error(f"Failed to start dashboard: {e}")

if __name__ == "__main__":
    run_dashboard()
