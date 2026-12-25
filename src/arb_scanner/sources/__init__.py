"""Источники данных: по одному файлу на источник (появляются на этапе 2)."""

import sqlite3

from arb_scanner.core.config import Config
from arb_scanner.core.runner import Job


def build_jobs(config: Config, connection: sqlite3.Connection) -> list[Job]:
    """Задачи сбора для планировщика. На этапе 1 источников ещё нет."""
    return []
