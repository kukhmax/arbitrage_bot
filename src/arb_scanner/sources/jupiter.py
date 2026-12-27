"""Котировка покупки LST за SOL через Jupiter Swap API v2.

Только цена: параметр taker не передаётся никогда, без него API не строит транзакцию.
"""

from typing import Any

from arb_scanner.core.http import SourceClient
from arb_scanner.sources.base import parsing

NAME = "jupiter"
SOL_MINT = "So11111111111111111111111111111111111111112"


def parse_quote(payload: Any, mint: str, lamports: int) -> int:
    """Сколько базовых единиц токена дают за lamports."""
    with parsing(NAME):
        if payload.get("errorCode") is not None:
            raise ValueError(f"отказ в котировке: {payload.get('errorCode')}")
        if payload.get("transaction") is not None:
            raise ValueError("в ответе транзакция, а нужна только цена")
        if (payload["inputMint"], payload["outputMint"]) != (SOL_MINT, mint):
            raise ValueError("котировка не по той паре")
        if int(payload["inAmount"]) != lamports:
            raise ValueError("котировка не на тот размер")
        received = int(payload["outAmount"])
        if received <= 0:
            raise ValueError("пустая котировка")
        return received


class Jupiter:
    def __init__(self, client: SourceClient) -> None:
        self._client = client

    async def buy(self, mint: str, lamports: int) -> int:
        params: dict[str, str | int] = {
            "inputMint": SOL_MINT,
            "outputMint": mint,
            "amount": lamports,
        }
        return parse_quote(
            await self._client.get_json("swap/v2/order", params=params), mint, lamports
        )
