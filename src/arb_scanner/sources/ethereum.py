"""Публичный RPC Ethereum: цена газа, курсы погашения и котировки LST. Только eth_call.

Адреса: docs.lido.fi/deployed-contracts, репозиторий rocket-pool/docs.rocketpool.net,
@uniswap/sdk-core (quoterAddress), пул Curve stETH проверен на этапе 0. Ответы за прошлые
блоки этот RPC не отдаёт (нужен платный токен), поэтому все вызовы идут по свежему блоку.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from arb_scanner.core.errors import BadResponseError
from arb_scanner.core.http import SourceClient
from arb_scanner.sources.base import parsing

NAME = "ethereum_rpc"
WEI = Decimal(10) ** 18

WSTETH = "0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0"
RETH = "0xae78736Cd615f374D3085123A210448E74Fc6393"
WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
QUOTER = "0xb27308f9F90D607463bb33eA1BeBb41C27CE5AB6"
CURVE_STETH = "0xDC24316b9AE028F1497c275EB9192a3Ea0f67022"
LIDO_QUEUE = "0x889edC2eDab5f40e902b864aD4d7AdE8E412F9B1"
# Комиссии пулов Uniswap V3. В пуле 0,3% ликвидности для этих пар почти нет (27.12.2026).
FEE_TIERS = (100, 500)

STETH_PER_WSTETH = "0x035faf82"  # stEthPerToken()
ETH_PER_RETH = "0xe6aa216c"  # getExchangeRate()
RETH_COLLATERAL = "0xd6eb5910"  # getTotalCollateral()
IS_PAUSED = "0xb187bd26"  # isPaused()
IS_BUNKER = "0x2b95b781"  # isBunkerModeActive()
UNFINALIZED = "0xd0fb84e8"  # unfinalizedStETH()
QUOTE_SINGLE = "0xf7729d43"  # quoteExactInputSingle(address,address,uint24,uint256,uint160)
GET_DY = "0x5e0d443f"  # get_dy(int128,int128,uint256), 0 это ETH, 1 это stETH


@dataclass(frozen=True)
class EthLst:
    steth_per_wsteth: Decimal
    eth_per_reth: Decimal
    reth_collateral: Decimal  # ETH, доступные для burn прямо сейчас
    queue_paused: bool
    bunker: bool
    unfinalized_steth: Decimal
    gas_price_wei: int
    quotes: dict[str, tuple[Decimal, str]]  # токен: (сколько получено за наш ETH, где)


def _word(value: int) -> str:
    return f"{value:064x}"


def _address(value: str) -> str:
    return _word(int(value, 16))


def _quote_data(token: str, fee: int, amount: int) -> str:
    return QUOTE_SINGLE + _address(WETH) + _address(token) + _word(fee) + _word(amount) + _word(0)


def lst_calls(amount_wei: int, block: str) -> list[dict[str, Any]]:
    """Один пакет JSON-RPC: все чтения по одному блоку. Порядок номеров важен для разбора."""
    calls = [
        (WSTETH, STETH_PER_WSTETH),
        (RETH, ETH_PER_RETH),
        (RETH, RETH_COLLATERAL),
        (LIDO_QUEUE, IS_PAUSED),
        (LIDO_QUEUE, IS_BUNKER),
        (LIDO_QUEUE, UNFINALIZED),
        *(
            (QUOTER, _quote_data(token, fee, amount_wei))
            for token in (WSTETH, RETH)
            for fee in FEE_TIERS
        ),
        (CURVE_STETH, GET_DY + _word(0) + _word(1) + _word(amount_wei)),
    ]
    batch: list[dict[str, Any]] = [
        {
            "jsonrpc": "2.0",
            "id": number,
            "method": "eth_call",
            "params": [{"to": to, "data": data}, block],
        }
        for number, (to, data) in enumerate(calls)
    ]
    batch.append({"jsonrpc": "2.0", "id": len(batch), "method": "eth_gasPrice", "params": []})
    return batch


def _number(result: str) -> int:
    """Первое 32-байтовое слово ответа. Пустой ответ это ошибка, а не ноль."""
    body = result.removeprefix("0x")
    if len(body) < 1:
        raise ValueError("пустой ответ eth_call")
    return int(body[:64], 16)


def parse_lst(payload: Any) -> EthLst:
    with parsing(NAME):
        # Котировка пула без ликвидности отвечает ошибкой: такой пул просто пропускаем.
        results = {item["id"]: item.get("result") for item in payload}

        def read(number: int) -> int:
            value = results[number]
            if value is None:
                raise ValueError(f"нет ответа на вызов {number}")
            return _number(value)

        def quote(number: int) -> Decimal:
            value = results.get(number)
            return Decimal(0) if value in (None, "0x") else Decimal(_number(value)) / WEI

        steth_per_wsteth = Decimal(read(0)) / WEI
        eth_per_reth = Decimal(read(1)) / WEI
        if steth_per_wsteth <= 0 or eth_per_reth <= 0:
            raise ValueError("курс погашения не положителен")

        tiers = len(FEE_TIERS)
        quotes: dict[str, tuple[Decimal, str]] = {}
        for index, token in enumerate(("wsteth", "reth")):
            found = [
                (quote(6 + index * tiers + i), f"Uniswap V3 {fee / 10_000:g}%")
                for i, fee in enumerate(FEE_TIERS)
            ]
            if token == "wsteth":  # ETH → stETH на Curve и обёртка по курсу, без проскальзывания
                found.append((quote(6 + 2 * tiers) / steth_per_wsteth, "Curve stETH и обёртка"))
            best = max(found, key=lambda item: item[0])
            if best[0] > 0:
                quotes[token] = best

        gas_price = read(7 + 2 * tiers)
        if gas_price <= 0:
            raise ValueError("цена газа не положительна")
        return EthLst(
            steth_per_wsteth=steth_per_wsteth,
            eth_per_reth=eth_per_reth,
            reth_collateral=Decimal(read(2)) / WEI,
            queue_paused=bool(read(3)),
            bunker=bool(read(4)),
            unfinalized_steth=Decimal(read(5)) / WEI,
            gas_price_wei=gas_price,
            quotes=quotes,
        )


def parse_gas_price(payload: Any) -> int:
    with parsing(NAME):
        value = int(payload["result"], 16)
        if value <= 0:
            raise ValueError("цена газа не положительна")
        return value


class EthereumRpc:
    def __init__(self, client: SourceClient) -> None:
        self._client = client

    async def _single(self, method: str) -> Any:
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": []}
        return await self._client.post_json("", body)

    async def gas_price_wei(self) -> int:
        return parse_gas_price(await self._single("eth_gasPrice"))

    async def block(self) -> str:
        payload = await self._single("eth_blockNumber")
        with parsing(NAME):
            block = payload["result"]
            int(block, 16)
            return str(block)

    async def lst(self, amount_wei: int) -> EthLst:
        payload = await self._client.post_json("", lst_calls(amount_wei, await self.block()))
        if not isinstance(payload, list):
            raise BadResponseError(NAME, "на пакет запросов пришёл не список")
        return parse_lst(payload)
