"""Тикеры разных бирж к общему виду: kPEPE, 1000PEPE и PEPE это одна монета."""

import re
from collections.abc import Mapping

# Строчная k только у приставки: имена монет на биржах записаны заглавными.
PREFIXED = re.compile(r"(k|1000000|10000|1000)([A-Z][A-Z0-9]*)")
MULTIPLIERS = {"k": 1000, "1000": 1000, "10000": 10_000, "1000000": 1_000_000}


def split_ticker(name: str) -> tuple[str, int]:
    """(монета, сколько монет в одной единице цены биржи)."""
    match = PREFIXED.fullmatch(name)
    if match is None:
        return name, 1
    return match[2], MULTIPLIERS[match[1]]


def canonical(venue: str, symbol: str, name: str, aliases: Mapping[str, str]) -> tuple[str, int]:
    """Как split_ticker, но ручная замена из конфига (ключ "биржа:рынок") важнее."""
    coin, multiplier = split_ticker(name)
    return aliases.get(f"{venue}:{symbol}", coin), multiplier
