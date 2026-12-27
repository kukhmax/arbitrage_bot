"""Очередь вывода Lido: сколько сейчас ждать заявку на такую сумму.

Описание: docs.lido.fi/integrations/api. finalizationIn в миллисекундах.
"""

from decimal import Decimal
from typing import Any

from arb_scanner.core.http import SourceClient
from arb_scanner.sources.base import parsing

NAME = "lido"


def parse_wait_s(payload: Any) -> int | None:
    """None: Lido сейчас не берётся назвать срок."""
    with parsing(NAME):
        if payload["status"] != "calculated":
            return None
        value = payload["requestInfo"]["finalizationIn"]
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ValueError(f"срок очереди {value!r}")
        return value // 1000


class Lido:
    def __init__(self, client: SourceClient) -> None:
        self._client = client

    async def wait_s(self, steth: Decimal) -> int | None:
        params = {"amount": format(steth.quantize(Decimal("0.0001")), "f")}
        return parse_wait_s(await self._client.get_json("v2/request-time/calculate", params=params))
