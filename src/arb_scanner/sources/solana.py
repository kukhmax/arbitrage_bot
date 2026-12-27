"""Публичный RPC Solana: состояние стейк-пулов и Marinade, эпоха. Только чтение счетов.

Раскладки: StakePool из @solana/spl-stake-pool 1.1.8 (src/layouts.ts), State Marinade из IDL
@marinade.finance/marinade-ts-sdk 6.1.0. Проверены на живых ответах: курс прошлой эпохи из
конца структуры чуть ниже текущего.
"""

import base64
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from arb_scanner.core.errors import BadResponseError
from arb_scanner.core.http import SourceClient
from arb_scanner.sources.base import parsing

NAME = "solana_rpc"
LAMPORTS = Decimal(10) ** 9  # в SOL; у JitoSOL, JupSOL и mSOL тоже 9 разрядов
ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def base58(data: bytes) -> str:
    number, text = int.from_bytes(data, "big"), ""
    while number:
        number, rest = divmod(number, 58)
        text = ALPHABET[rest] + text
    return "1" * (len(data) - len(data.lstrip(b"\0"))) + text


def _u64(data: bytes, offset: int) -> int:
    value = struct.unpack_from("<Q", data, offset)[0]
    assert isinstance(value, int)
    return value


def _u32(data: bytes, offset: int) -> int:
    value = struct.unpack_from("<I", data, offset)[0]
    assert isinstance(value, int)
    return value


@dataclass(frozen=True)
class StakePool:
    mint: str
    reserve: str
    rate: Decimal  # SOL за 1 токен
    last_update_epoch: int
    stake_withdrawal_fee: Decimal
    sol_withdrawal_fee: Decimal
    sol_withdraw_open: bool  # вывод из резерва без подписи владельца пула


@dataclass(frozen=True)
class Marinade:
    mint: str
    rate: Decimal
    delayed_unstake_fee: Decimal
    min_withdraw: Decimal  # SOL
    paused: bool


@dataclass(frozen=True)
class Epoch:
    number: int
    remaining_s: int
    length_s: int


class _Reader:
    """Последовательное чтение структуры borsh с полями переменной длины."""

    def __init__(self, data: bytes, offset: int) -> None:
        self.data, self.offset = data, offset

    def skip(self, size: int) -> None:
        self.offset += size

    def byte(self) -> int:
        value = self.data[self.offset]
        self.offset += 1
        return value

    def fee(self) -> Decimal:
        denominator, numerator = _u64(self.data, self.offset), _u64(self.data, self.offset + 8)
        self.offset += 16
        if numerator == 0:
            return Decimal(0)
        fee = Decimal(numerator) / Decimal(denominator)
        if not 0 <= fee < 1:
            raise ValueError(f"комиссия пула {numerator}/{denominator}")
        return fee

    def option(self, size: int) -> bool:
        """Option и FutureEpoch: байт признака и значение, если он не ноль."""
        present = self.byte() != 0
        if present:
            self.skip(size)
        return present


def parse_stake_pool(data: bytes, mint: str) -> StakePool:
    with parsing(NAME):
        if data[0] != 1:  # AccountType::StakePool
            raise ValueError("счёт не является стейк-пулом")
        if base58(data[162:194]) != mint:
            raise ValueError("пул выпускает другой токен")
        total, supply = _u64(data, 258), _u64(data, 266)
        if total <= 0 or supply <= 0:
            raise ValueError("пустой пул")
        reader = _Reader(data, 282)
        reader.skip(48)  # lockup
        reader.fee()  # epochFee
        reader.option(16)  # nextEpochFee
        reader.option(32)  # preferredDepositValidatorVoteAddress
        reader.option(32)  # preferredWithdrawValidatorVoteAddress
        reader.fee()  # stakeDepositFee
        stake_fee = reader.fee()
        reader.option(16)  # nextStakeWithdrawalFee
        reader.skip(1)  # stakeReferralFee
        reader.option(32)  # solDepositAuthority
        reader.fee()  # solDepositFee
        reader.skip(1)  # solReferralFee
        restricted = reader.option(32)  # solWithdrawAuthority
        sol_fee = reader.fee()
        return StakePool(
            mint=mint,
            reserve=base58(data[130:162]),
            rate=Decimal(total) / Decimal(supply),
            last_update_epoch=_u64(data, 274),
            stake_withdrawal_fee=stake_fee,
            sol_withdrawal_fee=sol_fee,
            sol_withdraw_open=not restricted,
        )


def parse_marinade(data: bytes, mint: str) -> Marinade:
    with parsing(NAME):
        if base58(data[8:40]) != mint:
            raise ValueError("состояние Marinade другого токена")
        price = _u64(data, 512)  # msol_price, масштаб 2^32
        paused = data[608]
        fee = Decimal(_u32(data, 609)) / 1_000_000  # bp_cents: 1 000 000 это 100%
        if price <= 0 or paused > 1 or not 0 <= fee < Decimal("0.1"):
            raise ValueError("раскладка Marinade не сходится")
        return Marinade(
            mint=mint,
            rate=Decimal(price) / 2**32,
            delayed_unstake_fee=fee,
            min_withdraw=Decimal(_u64(data, 552)) / LAMPORTS,
            paused=bool(paused),
        )


def parse_state(payload: Any) -> tuple[Epoch, list[bytes]]:
    """Ответ на пакет [эпоха, замеры слотов, счета]. Порядок ответов не гарантирован."""
    with parsing(NAME):
        results = {item["id"]: item["result"] for item in payload}
        info, samples, accounts = results[1], results[2], results[3]["value"]
        slots = sum(sample["numSlots"] for sample in samples)
        seconds = sum(sample["samplePeriodSecs"] for sample in samples)
        if slots <= 0 or seconds <= 0:
            raise ValueError("нет замеров длительности слота")
        total, done = info["slotsInEpoch"], info["slotIndex"]
        if not 0 <= done < total:
            raise ValueError("слот вне эпохи")
        epoch = Epoch(
            number=info["epoch"],
            remaining_s=(total - done) * seconds // slots,
            length_s=total * seconds // slots,
        )
        return epoch, [base64.b64decode(account["data"][0]) for account in accounts]


def parse_lamports(payload: Any) -> list[int]:
    with parsing(NAME):
        return [int(account["lamports"]) for account in payload["result"]["value"]]


class SolanaRpc:
    def __init__(self, client: SourceClient) -> None:
        self._client = client

    async def state(self, accounts: Sequence[str]) -> tuple[Epoch, list[bytes]]:
        batch = [
            {"jsonrpc": "2.0", "id": 1, "method": "getEpochInfo"},
            {"jsonrpc": "2.0", "id": 2, "method": "getRecentPerformanceSamples", "params": [10]},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "getMultipleAccounts",
                "params": [list(accounts), {"encoding": "base64"}],
            },
        ]
        payload = await self._client.post_json("", batch)
        if not isinstance(payload, list):
            raise BadResponseError(NAME, "на пакет запросов пришёл не список")
        return parse_state(payload)

    async def lamports(self, addresses: Sequence[str]) -> list[int]:
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getMultipleAccounts",
            "params": [
                list(addresses),
                {"encoding": "base64", "dataSlice": {"offset": 0, "length": 0}},
            ],
        }
        return parse_lamports(await self._client.post_json("", body))
