"""Публичный RPC Ethereum: только цена газа, для издержек виртуальной сделки."""

from decimal import Decimal
from typing import Any

from arb_scanner.core.http import SourceClient
from arb_scanner.sources.base import parsing

NAME = "ethereum_rpc"
WEI = Decimal(10) ** 18


def parse_gas_price(payload: Any) -> int:
    with parsing(NAME):
        value = int(payload["result"], 16)
        if value <= 0:
            raise ValueError("цена газа не положительна")
        return value


class EthereumRpc:
    def __init__(self, client: SourceClient) -> None:
        self._client = client

    async def gas_price_wei(self) -> int:
        body = {"jsonrpc": "2.0", "id": 1, "method": "eth_gasPrice", "params": []}
        return parse_gas_price(await self._client.post_json("", body))
