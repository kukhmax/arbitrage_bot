# Источники данных (этап 0)

Живые запросы и чтение документации: 25.12.2026, около 16:30 UTC.

Воспроизвести:

```bash
python3.15 scripts/probe.py && python3.15 scripts/probe_extra.py
python3.15 scripts/analyze_probe.py
```

Ответы лежат в `tests/fixtures/<источник>/` (длинные списки обрезаны до 5 элементов),
полные копии в `data/raw/` (не в git). Расчёты берут `data/raw/`, поэтому при повторном
запуске текущие значения будут другими.

## 0. Главные расхождения с постановкой

| № | Что ожидалось | Что на самом деле |
|---|---|---|
| 1 | У Extended своя ставка на каждом рынке | Из 199 крипто-перпетуалов только **33** на стакане. 166 — RFQ: их ставка берётся с Binance (делённая на интервал), а у части с Hyperliquid без изменений (docs.extended.exchange/trading/funding-payments). Стакан RFQ по REST индикативный |
| 2 | `fundings` Lighter отдаёт до 100 строк | До 750 (документация и опыт) |
| 3 | С 27.12.2026 Lighter меняет формулу фандинга | Только для рынков с `funding_premium_multiplier` < 100 (pre-IPO, prelaunch, часть RWA). Все рынки `strategy_index=2` (крипто) имеют 100 и не меняются |
| 4 | Ставка Lighter `fundings.rate` | **Проценты за час без знака**, знак в поле `direction`. `funding-rates` — доля за 8 часов. Разница в 100 и в 8 раз |
| 5 | Pendle: лимит 100 или 200 CU/мин | 200 CU/мин и 200 000 CU/нед: так говорят и документация, и заголовок `X-RateLimit-Limit` |
| 6 | Jupiter `lite-api` выводят из работы | Актуальный Swap API: `api.jup.ag/swap/v2` (репозиторий `jup-ag/agent-skills`). `GET /swap/v2/order` без `taker` даёт только котировку |
| 7 | Пути Morpho `v0` и `v1` | Для рынков Blue только `v0`; `v1` в OpenAPI есть лишь у `vaults-v2` |

## 1. Опыт на единицы

Базовая ставка 0,01% за 8 часов = **0,0000125 в час** (10,95% годовых простыми;
в документации Hyperliquid названо 11,6%, это с начислением процентов на проценты).

| Монета | Биржа | Текущая | Среднее за 24 ч | Мин … макс за 24 ч | Вывод |
|---|---|---|---|---|---|
| BTC | Hyperliquid | 0,0000125 | 0,0000116617 | 0,0000061268 … 0,0000125 | доля за час |
| BTC | Lighter `fundings` | 0,0012 (%) | 0,000012 после /100 | 0,000012 … 0,000012 | проценты за час |
| BTC | Lighter `funding-rates` | 0,000096 | — | — | доля за 8 ч (= 8 × 0,000012) |
| BTC | Extended | 0,000013 | 0,0000108333 | −0,00001 … 0,000013 | доля за час |
| ETH | Hyperliquid | 0,0000035318 | 0,0000056528 | −0,0000024012 … 0,0000125 | доля за час |
| ETH | Lighter `fundings` | 0,001 (%) | 0,0000119167 | 0,00001 … 0,000012 | проценты за час |
| ETH | Extended | 0,000013 | 0,0000129583 | 0,000012 … 0,000013 | доля за час |

Независимое доказательство для Lighter: поле `value` равно выплате в USD на 1 монету.
BTC: `value / index_price` = 0,00001200, это совпадает с `rate`/100, а не с `rate`.

Знак Lighter: у AAVE и ONDO `funding-rates` отрицательный (около −0,0005 и −0,00065),
в истории при этом `rate` положительный, `direction=short`. Значит `long` — платят лонги,
`short` — платят шорты.

Округление: Lighter отбрасывает всё мельче 0,0001% (вместо 0,00125% получается 0,0012%),
Extended округляет до 0,0001% (0,0013%). В спокойном рынке это даёт ложный «спред»
около 0,4–0,9% годовых.

## 2. Модуль A

### Hyperliquid — `POST https://api.hyperliquid.xyz/info`

| type | Поля | Единицы и знак |
|---|---|---|
| `metaAndAssetCtxs` | `universe[].name, szDecimals, maxLeverage, marginTableId, isDelisted`; `funding, openInterest, markPx, oraclePx, midPx, impactPxs, dayNtlVlm` | `funding` — доля за час, плюс = платит лонг; `openInterest` в монетах; `dayNtlVlm` в USD |
| `fundingHistory` | `coin, fundingRate, premium, time` (мс) | то же |
| `l2Book` | `levels` (биды, аски): `px, sz, n` | цена USD, размер в монетах; до 20 уровней на сторону |
| `predictedFundings` | ставки Binance, Bybit, HL с `fundingIntervalHours` | доля за интервал |

- Частота фандинга: каждый час, выплата по цене оракула.
- Лимит: 1200 веса в минуту на IP. `l2Book` — 2, прочие info — 20, `fundingHistory` плюс вес
  за каждые 20 строк. При первом прогоне два `l2Book` получили 429, повтор прошёл
  (вероятно, общий IP облачной машины).
- История: 500 записей за запрос, начиная со `startTime` (листать вперёд). BTC с 12.05.2023.
- Комиссии (tier 0, перпетуалы): taker 0,045%, maker 0,015% — совпадает с постановкой.
- Поддерживающая маржа: половина начальной при максимальном плече (таблицы `marginTables`).

### Lighter — `https://mainnet.zklighter.elliot.ai/api/v1/`

| Метод | Поля | Единицы |
|---|---|---|
| `funding-rates` | `market_id, exchange, symbol, rate` | доля за **8 часов**; внутри есть binance, bybit, hyperliquid — брать только `exchange=lighter` |
| `fundings?market_id&resolution=1h&start_timestamp&end_timestamp&count_back` | `timestamp` (с), `value`, `rate`, `direction` | `rate` в **процентах за час**, без знака |
| `orderBookDetails` | `symbol, market_id, status, strategy_index, mark_price, index_price, open_interest, open_interest_usd, taker_fee, maker_fee, min_initial_margin_fraction, maintenance_margin_fraction, multiplier` | маржа в базисных пунктах (BTC: 200 = 2% начальная, 120 = 1,2% поддерживающая) |
| `orderBookOrders?market_id&limit` | `asks[], bids[]`: `price, remaining_base_amount` | отдельные ордера, не уровни |

- Лимит стандартного аккаунта: **60 запросов в минуту**. Для 125 стаканов раз в 5 минут это
  25 запросов в минуту: проходит, но загрузку истории надо растягивать.
- История: 750 строк за запрос, возвращаются самые свежие (листать назад по `end_timestamp`).
  Самая ранняя доступная дата не проверена.
- Комиссии Standard: 0% maker и taker, задержка taker 300 мс; TWAP и RFQ 0,01%.
- Поля категории нет. `strategy_index`: 2 — крипто, 3 — сырьё, 4 — валюты, 5 и 6 — акции,
  7 — смешанные. Это наблюдение по составу списков, в документации не найдено.

### Extended — `https://api.starknet.extended.exchange/api/v1/`

| Метод | Поля | Единицы |
|---|---|---|
| `info/markets` | `name, assetName, category, type, status, isRfq`; `marketStats.fundingRate, markPrice, indexPrice, openInterest, openInterestBase, dailyVolume, nextFundingRate`; `tradingConfig.riskFactorConfig, hourlyFundingRateCap` | `fundingRate` — доля за час; `nextFundingRate` — это время (мс), а не ставка; `openInterest` в USD |
| `info/{market}/funding?startTime&endTime` | `m, f, T` (мс) | `f` — доля за час, плюс = платит лонг |
| `info/markets/{market}/orderbook` | `bid[], ask[]` | цена USD, размер в монетах; у BTC тысячи уровней |

- `User-Agent` передавался во всех запросах. Лимит: 1000 в минуту на IP.
- История: до 10 000 строк, свежие первыми (для BTC с 04.11.2025, листать назад).
- Комиссии, первый уровень: taker **0,035%** крипто (0,015% RWA), maker 0%.
- Поддерживающая маржа = половина начальной для ступени размера (`riskFactor`; BTC 2% → 1%).
- Фильтр: `category=Crypto`, `type=PERPETUAL`, `status=ACTIVE`.

### Проверено на этапе 2 (25.12.2026)

`scripts/probe_stage2.py`, ответы в фикстурах.

- **Lighter `open_interest_usd` вдвое больше** `open_interest × mark_price` (BTC: 191,5 против
  95,7 млн USD), видимо считает обе стороны. Сканер берёт `open_interest × mark_price`, как у
  других бирж. Что именно удваивается, в документации не проверено.
- `orderBookOrders`: `limit` не больше 250 (на 500 ответ 400 `invalid param`).
- История листается окнами: Hyperliquid `startTime` + `endTime` (сканер берёт по 480 ч),
  Lighter `end_timestamp` (по 720 ч), Extended отдаёт 2160 часов одним ответом.
- Метки выплат идут чуть позже часа (Hyperliquid до 0,2 с, Extended до 0,9 с), у Lighter
  ровные. Сканер округляет до ближайшего часа, исходную метку хранит.
- Hyperliquid отвечал 429, когда 129 стаканов запрашивались одной пачкой, хотя по весу это
  меньше четверти минутного лимита. Подача сделана ровной (90 веса за 18 с), отказы стали реже, но не
  исчезли: все проходят с повторной попытки. Проверялось с общего IP облачной машины.

### Свечи для бэктеста (проверено на этапе 3, 26.12.2026)

`scripts/probe_stage3.py`, ответы в фикстурах. Во всех трёх метка свечи это **начало**
интервала в миллисекундах.

| Биржа | Запрос | Цена | Порядок | За один запрос |
|---|---|---|---|---|
| Hyperliquid | `POST /info` `candleSnapshot` | только сделки | старые первыми | хранится лишь 5000 последних свечей |
| Lighter | `GET markPriceCandles` | mark | старые первыми | не больше 500 |
| Extended | `GET info/candles/{market}/mark-prices` | mark | **новые первыми** | до 2800 (по документации) |

- **Расхождение с документацией Lighter:** заданные `start_timestamp` и `end_timestamp` не
  определяют окно. Число строк задаёт `count_back` (не больше 500), начало окна не
  соблюдается. Листать надо назад через `end_timestamp`, лишнее отбрасывать самому.
- Путь `candlesticks` у Lighter отвечает 403. Работают `candles` (сделки) и
  `markPriceCandles`.
- Из-за предела в 5000 свечей 90 дней у Hyperliquid берутся 30-минутными свечами
  (5-минутных хватило бы примерно на 17 дней).

### Общие монеты

Крипто-перпетуалы: Hyperliquid 177, Lighter 125 (`strategy_index` 2 и 7), Extended 199.

| Пара | Общих | Заблокировано (цены расходятся > 2%) | Из общих Extended на стакане |
|---|---|---|---|
| Hyperliquid – Lighter | 99 | 0 | — |
| Hyperliquid – Extended | 116 | 0 | 33 |
| Lighter – Extended | 90 | 1: PRL (разные активы, 2648%) | 33 |

На всех трёх биржах 86 монет. Множители: у Hyperliquid `kPEPE`, у Lighter `1000PEPE`.

## 3. Модуль B

### Pendle — `https://api-v2.pendle.finance/core`

- `GET /v2/markets/all?limit=100&skip=N`: `total, results[]`: `name, address, chainId, expiry,
  pt` (`"chainId-адрес"`), `details.impliedApy` (доля), `details.liquidity`, `details.totalTvl`
  (USD), `details.feeRate`.
- `GET /v3/{chainId}/markets/{address}/historical-data`: `total, timestamp_start,
  timestamp_end, results[]` с почасовыми `impliedApy, baseApy, tvl`. Один ответ покрывает
  около 1440 часов (60 дней) самое большее, дальше листать по времени (параметры не проверены).
- Лимит: 200 CU/мин, 200 000 CU/нед (в среднем 19,8 CU/мин). Стоимость в `x-computing-unit`:
  список 2, история 3.
- Цены PT в базовом активе в этих ответах не проверялись (нужны для этапа 6).

### Morpho — `https://api.morpho.org/v0/blue`

- `GET /markets?listed=true&limit=100&cursor=…`: `chain_id, market_id, loan_token,
  collateral_token, oracle_address, irm_address, lltv_wad` (масштаб 1e18).
- `/markets/{chainId}:{marketId}/state`: `total_supply_assets, total_borrow_assets` в минимальных
  единицах токена займа (USDC: 6 знаков).
- `/apy-averages`: `borrow_apy_averages` `6h, 24h, 7d, 30d…` — доли; `30d=null` у молодых рынков.
- `/apy/history?lookback=thirty_days`, `/state/history?lookback=thirty_days`: по дням.
  Для максимума за 30 дней брать отсюда.
- `/liquidity`: `market_liquidity` в минимальных единицах.
- Лимит 750 в минуту на IP, при 429 `Retry-After: 600`.

### Aave V3 — `POST https://api.v3.aave.com/graphql`

- `markets(request:{chainIds})`: `reserves[].underlyingToken{symbol,address}, isFrozen, isPaused,
  supplyInfo{apy, maxLTV, liquidationThreshold, canBeCollateral, supplyCapReached},
  borrowInfo{apy, availableLiquidity, borrowCapReached}`; `eModeCategories[]`.
- APY и пороги — доли в виде строк.
- Залог PT часто включён только через E-Mode: проверять и его.
- Лимиты запросов: заголовков нет, в прочитанной документации не найдено.
- Supply APY USDC, Ethereum Core: 3,63%.

### PT в залоге

Сопоставление по адресу токена и сети. Из 870 рынков Pendle не истекли 84.

- В залоге: Morpho (только `listed=true`) — 22, Aave — 2, пересечения нет, всего **24**.
- Срок 14–180 дней: 22. Из них ликвидность пула ≥ 1 млн USD: 10, **≥ 5 млн: только 1**
  (PT-reUSD, Ethereum, 6,1 млн, 145 дней, implied 8,12%, LLTV 91,5%).

## 4. Модуль C

| Токен | Курс погашения | Курс 25.12 | Котировка | Цена/курс, разница |
|---|---|---|---|---|
| wstETH | `stEthPerToken()` `0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0` | 1,252980 stETH | Uniswap V3 quoter, fee 0,01%, 1 wstETH | 0,082% |
| rETH | `getExchangeRate()` `0xae78736Cd615f374D3085123A210448E74Fc6393` | 1,178489 ETH | то же, 1 rETH | 0,791% |
| JitoSOL | стейк-пул `Jito4APyf642JPZPx3hGc6WWJ8zPKtRbRs4P815Awbb` | 1,318626 SOL | Jupiter v2, 1 SOL | 0,087% |
| JupSOL | стейк-пул `8VpRhuxa7sUUepdY3kQiTmX9rS5vx4WgaXiAnXq4KCtr` | 1,226463 SOL | Jupiter v2 | 0,043% |
| mSOL | состояние Marinade `8szGkuLTAux9XMgZ2vtY39jVSowEcpBfFfD8hXSEqdGC` | 1,426041 SOL | Jupiter v2 | 0,098% |

Курс и котировка есть для всех пяти.

Важно:

- **Котировки ETH — это продажа LST, а по формуле 5.3 нужна покупка.** Разница здесь не
  дисконт покупки: на этапе 7 котировать ETH → LST.
- Пул Uniswap с комиссией 0,05% для wstETH даёт цену на 15,6% хуже курса (мелкий пул).
  Одного пула мало: нужен выбор лучшего из нескольких.
- stETH → ETH на Curve `0xDC24316b9AE028F1497c275EB9192a3Ea0f67022`: 0,999182.
- SPL StakePool: курс = `total_lamports / pool_token_supply` (смещения 258 и 266).
  `pool_mint` (смещение 162) совпал с минтом токена. Marinade: `msol_price` (u64 / 2^32),
  смещение 512 выведено из IDL репозитория `marinade-finance/marinade-ts-sdk`.
- Очередь Lido: `GET https://wq-api.lido.fi/v2/request-time/calculate?amount=1`,
  `finalizationIn` в **миллисекундах**, сейчас **19,8 дня**. Путь `/v2/request-time` требует
  `ids` заявок. Лимит по заголовку 30.
- Адреса: docs.lido.fi/deployed-contracts, репозиторий `rocket-pool/docs.rocketpool.net`,
  `Uniswap/v3-periphery/deploys.md`, www.jito.network/docs, `marinade-ts-sdk`. Адрес пула
  JupSOL взят из стороннего репозитория и проверен по `pool_mint` в цепочке.
- RPC: `ethereum-rpc.publicnode.com` и `api.mainnet-beta.solana.com` — публичные, без ключа,
  гарантий нет. Для VPS нужен запасной.
- Jupiter отвечает без ключа (в заголовках остаток 19 из примерно 20 в коротком окне);
  с бесплатным ключом, по постановке, 1 запрос в секунду — не проверено.

### Не проверено

Сроки выхода из стейкинга Solana, условия и комиссия погашения Rocket Pool, комиссии
погашения остальных токенов.

## Telegram Bot API (26.12.2026)

Не источник данных: сюда бот только отправляет сообщения и отсюда получает команды владельца.
**Живыми запросами не проверено:** без токена проверять нечего, а из облака хост недоступен.
Обращения идут через библиотеку `aiogram` 3.34.0 (github.com/aiogram/aiogram), сохранённых
ответов в `tests/fixtures/` нет. Проверка на сервере: ответ на `/start` и сообщение «Бот
запущен».
