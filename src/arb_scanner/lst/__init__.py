"""Модуль C: дисконты стейкинг-токенов. Здесь список токенов и их адреса."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Token:
    key: str
    name: str
    base: str  # ETH или SOL: в этой монете идёт весь расчёт
    mint: str | None = None  # Solana: минт токена
    account: str | None = None  # Solana: стейк-пул или состояние Marinade


# Адреса Solana: www.jito.network/docs, @marinade.finance/marinade-ts-sdk; пул JupSOL взят из
# стороннего репозитория и проверен по pool_mint в цепочке (этап 0).
TOKENS = (
    Token("wsteth", "wstETH", "ETH"),
    Token("reth", "rETH", "ETH"),
    Token(
        "jitosol",
        "JitoSOL",
        "SOL",
        "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn",
        "Jito4APyf642JPZPx3hGc6WWJ8zPKtRbRs4P815Awbb",
    ),
    Token(
        "jupsol",
        "JupSOL",
        "SOL",
        "jupSoLaHXQiZZTSfEWMTRRgpnyFm8f6sZdosWBjx93v",
        "8VpRhuxa7sUUepdY3kQiTmX9rS5vx4WgaXiAnXq4KCtr",
    ),
    Token(
        "msol",
        "mSOL",
        "SOL",
        "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So",
        "8szGkuLTAux9XMgZ2vtY39jVSowEcpBfFfD8hXSEqdGC",
    ),
)
BY_KEY = {token.key: token for token in TOKENS}
