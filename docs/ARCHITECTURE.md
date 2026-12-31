# Архітектура

## Принципи

1. **Спочатку читання.** Усе, що змінює стан (ордери), з'являється останнім, за окремими запобіжниками (див. SECURITY.md).
2. **Кожне число має джерело.** Інструмент повертає конверт з `evidence` (провайдер, виклик, аргументи, час, cache-hit). Цей патерн узято з `dt_edu` у DOUBLETOP й підсилено.
3. **Збій одного джерела не валить відповідь.** Помилка провайдера стає записом у `missing` з класом причини, а решта даних повертається.
4. **Математика окремо від мережі.** `analytics/` складається з чистих функцій без I/O, і їх тестують на реальних зразках.
5. **Один довгоживучий процес.** Сервер має працювати, поки ви спите: це вимагає збереження стану, фонових задач і деплою на постійно ввімкнену машину (Фаза 2).

## Шари

```
Claude (Desktop / Code / claude.ai)
        │  MCP (stdio або streamable-http)
┌───────▼──────────────────────────────────────────┐
│ tools/        тонкі MCP-інструменти, повертають Envelope │
├──────────────────────────────────────────────────┤
│ analytics/    чисті функції: Black-76, smile, GEX, basis, │
│               ймовірності, odds, стакан (без I/O)         │
├──────────────────────────────────────────────────┤
│ providers/    Deribit · Hyperliquid · ccxt-біржі · (далі…)│
├──────────────────────────────────────────────────┤
│ core/         Http (retry, rate-limit, cache), TTLCache,  │
│               HealthRegistry, Envelope/Evidence, errors    │
└──────────────────────────────────────────────────┘
Фаза 2–3 (є): store/ (SQLite, міграції) · collector/ (планувальник, знімки, паперові рушії) · alerts/ · rules/ (DSL) · prompts/ · data/ (сіди) · features.py (перемикачі з deploy/features.env) · http_auth.py
Фаза 4 (лише демо): execution/ (ExecutionGuard, демо-трейдер на Bybit Demo Trading за ADR 0007; live-режиму нема — ADR 0005)
```

`runtime.py` збирає налаштування, кеш, health і провайдерів в один об'єкт `Runtime`. Інструменти отримують його через замикання `register(server, rt)`, тому в тестах підміняються транспорт, біржі й годинник (`rt.now`).

## Контракт відповіді (Envelope)

```json
{
  "ok": true,
  "data": { "...": "..." },
  "evidence": [{"provider": "deribit", "tool": "public/get_book_summary_by_currency",
                "args": {"currency": "BTC", "kind": "option"}, "fetched_at": "…", "latency_ms": 212, "cached": false}],
  "missing":  [{"field": "funding:okx", "provider": "ccxt:okx", "reason": "rate_limited", "detail": "…"}],
  "warnings": ["okx: funding interval not reported, assumed 8h"],
  "as_of": "2026-10-10T13:07:00+00:00"
}
```

Класи причин (`core/errors.py`): `config`, `auth`, `network`, `rate_limited`, `provider_tier`, `data_unavailable`, `backend_error`, `unknown`.

Невідомі назви аргументів (SDK їх мовчки відкидає): `DeskServer.call_tool` (`server.py`, `unknown_args.py`) звіряє ключі з `inputSchema.properties`; інструмент читання працює як раніше і отримує перше попередження у `warnings` (які ключі проігноровано, які параметри є), інструмент, що пише в сховище (`STORE_WRITE_TOOLS`), відмовляє конвертом `ok=false` (`missing: arguments`, `invalid_input`) і нічого не пише.

## Конвенції одиниць (не змінювати без міграції)

| Величина | Одиниця |
|---|---|
| IV, ставки, funding, basis | десяткові дроби (0.45 = 45 %) |
| funding «річний» | простий, без капіталізації |
| Greeks | Black-76, r = 0, форвард експірації. vega на 1 пункт вола, theta на календарний день, у USD на 1 одиницю базового активу |
| Open interest | в одиницях базового активу (BTC), для Deribit-ф'ючерсів в USD |
| Час | UTC, ISO-8601 або epoch ms (суфікс `_ms`) |
| Експірації Deribit | 08:00 UTC; токен без нуля попереду (`5NOV26`) |

## Deribit: два хости

- `rt.deribit` працює з `www.deribit.com/api/v2`: живі дані інструментів, DVOL, `delivery_prices` (історія розрахункових цін, USD) і `funding_rate_history` (погодинний funding перпа, `interest_1h`; ≤ 744 записів за запит).
- `rt.deribit_history` — той самий клас `Deribit` на архівному хості `history.deribit.com/api/v2`, з окремим rate-limit 5 запитів/с і окремим записом `deribit_history` у health. Лише він віддає угоди давно експірованих інструментів:
  - `last_trades_by_currency_and_time`;
  - `last_trades_by_instrument_and_time`.

  Обидва методи повертають до 1000 угод, пагінація за `timestamp`; `iv` у відсотках, ціни опціонів у BTC.

`delivery_prices` і funding на history-хості дають HTTP 400. Використовується дослідницькими скриптами (`scripts/verify_put_skew.py`, `scripts/verify_dated_basis.py`) і завданням колектора `radar_archive` (архів поверхні, з 22.10); MCP-інструменти його не викликають.

`tradingview_chart_data` (OHLCV одного інструмента, `resolution` у хвилинах або `1D`) працює на обох хостах, зокрема для давно експірованих ф'ючерсів (перевірено BTC-28JUN19, 2026-10-14).

## ccxt: сирі публічні ендпоінти

`Exchanges.public_get(ex_id, endpoint, params)` викликає неявний ендпоінт ccxt (наприклад, `fapiPublicGetContinuousKlines`, `fapiPublicGetIndexPriceKlines`, `fapiPublicGetKlines` для експірованих USDT-M квартальних) через `_call`, тобто з health і `Evidence`. Дозволено лише `*PublicGet*`; приватні або змінні ендпоінти відхиляються з `ProviderError(reason="config")`. Призначено лише для дослідницьких скриптів.

## Сховище: схема SQLite

Джерело правди — `src/tradedesk/store/schema.py` (`SCHEMA_VERSION`, словник `MIGRATIONS`; блок міграції і `user_version` в одній транзакції). Зараз версія **52**. Останні міграції (39–41 — див. коментарі в `schema.py`):

| Версія | Що додано | Хто пише | Поля й примітки |
|---|---|---|---|
| 35 | стовпець `demo_trade.version` (`TEXT`) | демо-трейдер під час входу | тег версії правил сетапу з `analytics/setup_versions.EPOCHS` (напр. `v8`); `NULL` — угода до цього стовпця, версію тоді беруть за часом відкриття |
| 36 | таблиця `option_leg_snapshot`, ключ `(day, currency, role)`, `WITHOUT ROWID` | колектор `option_legs` (`collector/option_legs.py`, `TRADEDESK_COLLECT_OPTION_LEGS_ENABLED`) | добові котирування ніг тижневого кондора Deribit, BTC і ETH, від 09:00 UTC, найближча п'ятнична експірація 08:00; 10 ролей на день (`atm_p`, `atm_c`, `sp25`, `sc25`, `sp10`, `sc10`, `lp`, `lc`, `lp15`, `lc15`) і сб–чт до 10 рядків `hold_<role>` (інструменти останнього п'ятничного входу); `bid` / `ask` / `mark` у монеті на 1 монету базового активу, IV і `dist` — десяткові дроби, `delta` — Black-76 на `forward`, r = 0; перший знімок дня зберігається (з 26.11 той самий запуск після паузи 15 с ще раз питає тікери, що впали на 429, і міняє в рядках `summary` лише стовпці котирування; `ts` і решта лишаються); не чиститься. Картка structural-edges-depth, пункт 8d |
| 37 | таблиця `global_snapshot`, ключ `day` | щоденна задача пропозиції (`_collect_supply` у `collector/scheduler.py`, разом із `supply_snapshot`) | добовий знімок CoinGecko `/global`: `total_market_cap`, `total_volume` (USD, 24 год), `btc_dominance`, `eth_dominance`, `mcap_change_24h` (десяткові дроби), `active_cryptocurrencies`; один рядок на день UTC, пізніший знімок замінює; продовжує історію `_global` з DoubleTop (`~/private/data/coingecko`, 2013 – 02.11.2026). Збій `/global` лише логується, `supply_snapshot` пишеться |
| 38 | стовпці `pm_gap_outcome.closed_ts`, `pm_gap_outcome.gone_ts` (`INTEGER`, unix с) | колектор `pm_gap` (`record_closures` і `resolve_outcomes` у `collector/pm_gap.py`) | `closed_ts` — `closedTime` Gamma (перший записаний); `gone_ts` — запуск колектора, який знайшов ринок поза списком відкритих до його `end_ts`, а Gamma сказала `closed` (touch-ринки закриваються, щойно рівень досягнуто); не закритий ринок не пишеться; лише вперед, старі рядки `NULL`. Відповідь власника «1+3» на Q-20261103-1 |
| 42 | таблиця `trader_polls`, ключ `(venue, ts, account)`, `WITHOUT ROWID`; `trader_positions` більше не чистий журнал змін | колектор `trader_positions` (`_collect_trader_positions` у `collector/scheduler.py`) | маркер опитування HL: до першого запиту запуску однією транзакцією `ok = 0` для кожного акаунта наміченого списку, після вдалого запиту (рядки вже записано) `ok = 1`; `ts` той самий, що в рядків запуску; не вдалося записати маркери — запуск нікого не опитує. Крім змін, `trader_positions` на **кожному** запуску дістає рядок кожної позиції HL з `positionValue` ≥ $2.5 млн (поточні side, size, value_usd, liq_px); повтор при відтворенні змінює лише ці значення й час рядка, розмір порівнюють із точністю журналу (4 значущі цифри, `smart_money.same_size`). Не чиститься (≥ 60 днів для повторної лічби). Картка hl-whale-liquidation-magnet, ред. 3 (і) і ред. 4 (іі) |
| 43 | стовпці `option_xvenue_snapshot.d_miss`, `option_xvenue_snapshot.b_miss` (`TEXT`) | колектор `option_xvenue` (`collector/option_xvenue.py`) | чому нема ноги Deribit / Bybit: `NULL` — нога є; `not_listed` — ланцюжок біржі прочитано, такого страйку / типу / експірації нема; причина `ProviderError` власного запиту ноги (`rate_limited`, `backend_error`, `network`, …); `summary:<причина>` (лише Deribit) — впав book summary, тікерів не питали; `bad_response` — біржа відповіла непридатним (тікер Deribit; з 26.11 також тіло тікерів Bybit без `result.list`, ланцюжок не прочитано: раніше такі рядки отримували `not_listed`). Старі рядки `NULL` (20–25.11 ноги Deribit губились на HTTP 429). [Зміни](changes/2026-11-25-deribit-collector-gaps.md) |
| 44 | таблиця `pm_cpi_snapshot`, ключ `day` | колектор `pm_cpi_snapshot` (`collector/pm_cpi_snapshot.py`, `TRADEDESK_COLLECT_PM_CPI_ENABLED`; правила — `analytics/pm_cpi.py`, провайдер `providers/clevelandfed.py`) | один рядок на **кожен** день UTC, вихідні теж (T−3 / T−1 деяких релізів падають на вихідні): вікно 15:30–17:00 UTC, дозаповнення до 21:00 з `late = 1` (лише якщо після 17:00 справді прийшов файл або книга). Nowcast Клівленда (`nowcast_year.json` / `nowcast_month.json`): штамп `_comment`, день останньої денної точки, `cf_fresh`, цільовий місяць релізу з файлу YoY (без лінії «CPI <міс>») і попередній, власна ціль файлу MoM (`mom_target`; розходиться з `target` — запис у `missing`), останні headline / core YoY і MoM **для `target`** у **відсотках, як публікує Клівленд** (`*_pct`, 3.79 = 3.79 %; одиниця діапазонів Polymarket, не десятковий дріб, на відміну від `basis_pct`; інструмент чи аналітика на цих стовпцях мають віддавати дроби), усі денні точки цих і трьох найновіших місяців (`cf_points`), сирі файли zlib (`cf_year_z` / `cf_month_z`, ≈ 0.33 МБ кожен, для порівняння вінтажів) з `cf_*_sha` (sha256). Якщо байти файлу збігаються з останнім збереженим у попередньому рядку (вихідні, свята), файл не зберігається вдруге: `cf_*_z` = NULL, `cf_*_ref` — день рядка з тими байтами. Файл, що не розбирається (не JSON, нема цілі), лишається сирими байтами з позначкою в `missing`, доки нема кращого; порівняння «новіший» — за пізнішим із дня штампа й дня останньої точки, тож файл без `_comment` не відкидається. Книги YES кожного діапазону активних подій серій Polymarket 5, 10007, 10008, 11905, 12054: верх книги (best bid / ask, розмір у USD), `endDate`, час книги на біржі й читання (`books`, JSON, з кількістю подій і діапазонів по серіях `counts`; порожній список однієї з чотирьох основних серій — пропуск, а не факт), усі рівні обох боків стиснуто (`books_depth_z`). **Пара книги ↔ nowcast:** основний набір — пара nowcast, лише коли кожну книгу прочитано не раніше завантаження обох збережених файлів (`books_paired = 1`); якщо такт зберіг новіший файл (сьогоднішній на повторі о 16:05), усі книги, прочитані до нього, читаються знову в тому ж такті, а витіснені переходять у `books_early` зі своїм `read_ts` і `superseded_ts` (не губляться й тоді, коли перечитування не вдалось: тоді вони лишаються в основному наборі, а рядок — `partial`). `gone_ts` у `books` діапазон отримує лише за доказом, що ринок закрився: `closed: true` у переліку серії або, коли його нема в повному переліку й CLOB не дав книги, відповідь Gamma `/markets/{id}` з `closed: true` (≤ 20 запитів за такт, по черзі: спершу ще не питані, далі найдавніше питані за `confirm_ts` діапазону, тож ті, що стало не підтверджуються, не затримують решту; пункт 483). Книга лишається, але в перевірку пари він не входить і більше не перечитується. Сама відсутність у переліку нічого не доводить: діапазон лишається живим, його збережений токен іде в той самий `/books`, а книга, якої не отримано, — запис у `missing` (пункт 482). Копія з тим самим штампом і точками, але іншими байтами, замінює збережену, крім випадку, коли це байти будь-якого попереднього рядка (A → B → A лишає B). `status`: `complete`, `stale` (файл не цього дня: вихідні, свято, Клівленд не оновив), `partial` (чогось нема або книги не в парі; `missing` — JSON останньої спроби). Перезапуск у вікні дописує той самий рядок. Не чиститься (будній день із новим файлом ≈ 0.7 МБ, день без нового файлу ≈ 36 КБ; повні книги ≈ 9 КБ/рядок). Пункт 480 постійної картки, [зміни](changes/2026-11-26-pm-cpi-snapshot-job.md) |
| 45 | стовпці `coinalyze_history.liq_long_usd`, `coinalyze_history.liq_short_usd` (`REAL`) | колектор `coinalyze_history` (`collector/coinalyze_history.py`) | денні ліквідації Coinalyze, метрика `liq_usd`: один рядок на (символ, день), обидва стовпці заповнені; на рядках інших метрик `NULL` (і стовпці інших метрик `NULL` на рядках `liq_usd`). USD = монети Coinalyze × close дня (у дні обвалу зсунуті), дані бірж (занижують примусові закриття), одна біржа на символ — не сума ринку. День, якого API не дав, рядка не має (невідомо, а не нуль). Сходинки рівня (рядки не змінено, застереження для читача; [звіт](verification/2026-11-28-coinalyze-bybit-break.md), п. 4f): рядки `BTCUSDT.6` / `ETHUSDT.6` з `ts` < 2025-03-07 непорівнянні з пізнішими й між собою через ≈ 2024-10-31 (рівні, відношення й суми `.A + .6` через ці дати не брати); рівні `.A` через ≈ 2026-04-13 можуть бути непорівнянні (не перевірено, п. 4e). Картка doubletop-to-ours, пункт 4c, [зміни](changes/2026-11-28-coinalyze-liq-history.md) |
| 46 | стовпець `liquidations.qty_src` (`TEXT`) | колектор ліквідацій (`parse_binance_force_order` у `providers/liquidations.py`) | з якого поля повідомлення взято кількість: Binance `z` (накопичена виконана кількість; будь-який кінцевий статус, NEW / PARTIALLY_FILLED не пишуться) або `q` (лише коли `z` нема і статус FILLED); з 05.12 для інверсних COIN-M (`*USD_PERP`, `*USD_YYMMDD`, той самий потік) — `z:coinm` / `q:coinm`: контракти переведено в USD (× `contractSize` з `dapi/v1/exchangeInfo`) і монети, а рядки COIN-M без цієї позначки (контракти × ціна) виправляє під час читання `analytics/liquidation_rows.correct_binance_coinm` ([зміни](changes/2026-12-05-binance-coinm-liquidations.md)); `NULL` — рядки Bybit / OKX і **всі рядки Binance, записані старим парсером** (брав `l`, кількість останнього виконання: кількість і USD занижені в кілька разів, дисбаланс у USD зміщений до шортів; відновити не можна). Позначку пише сам парсер, тож межа точна незалежно від часу деплою; `liquidations_summary` і метрики правил `liquidations_*` попереджають, коли у вікні є такі рядки. Картка doubletop-to-ours, пункт 4d, [зміни](changes/2026-11-28-binance-liq-parser.md) |
| 47 | таблиця `journal_stop_moves`, ключ `id` (`AUTOINCREMENT`), індекс `journal_id` | `/movestop` у Telegram (`scripts/journal_movestop_tg.py`); читають `dashboard.journal_with_stop_moves` і `rules_weekly_tg` (лише читання) | переноси стопу відкритої угоди журналу для правила 7 «стоп не відсувати»: `journal_id`, `ts` (час команди, unix с), `old_stop` (новий стоп попереднього дійсного переносу, інакше `journal.stop`; `NULL` — стопу до переносу не було), `new_stop`, `note`, `void` (1 — скасовано `/movestop ID undo`: лише останній дійсний перенос відкритої угоди; рядок лишається, але ніде не враховується). Порядок переносів і «поточний» стоп — за `id`, не за `ts` (годинник може відступити). `journal.stop` не змінюється: це стоп на відкритті, від нього рахуються правила 1 і 5. Без зовнішнього ключа, не чиститься. [Зміни](changes/2026-12-05-stop-move-rule7.md) |
| 48 | таблиця `margin_borrow_snapshot`, ключ `(ts, asset)`, `WITHOUT ROWID` | колектор `margin_borrow` (`collector/margin_borrow.py`, `TRADEDESK_COLLECT_MARGIN_BORROW_ENABLED`) | маржинальні позики Binance за ковзні 24 год, один знімок на годину UTC: `ts` — `calculationTime` біржі (unix с), `borrow` / `repay` у монетах, `borrow_usd` / `repay_usd` у USDT за перерахунком Binance, `fetched_ts`; валові потоки, не залишок боргу, вікна ближчі за 24 год перекриваються; повтор `calculationTime` рядків не дублює; ≈ 0.6 МБ/добу, `TRADEDESK_RETENTION_MARGIN_BORROW_DAYS` (0 — не чиститься) |
| 49 | таблиця `margin_signal_event`, ключ `(asset, snapshot_ts)`, індекс `(done, entry_ts)` | колектор `margin_signal` (`collector/margin_signal.py`, `TRADEDESK_COLLECT_MARGIN_SIGNAL_ENABLED`) | події живого сканера марж-позик (позичено : повернуто ≥ 3, нетто ≥ $100k за 24 год), вхід на відкритті хвилини після тіку, ціни й `ret_*` шорту через 1 / 3 / 7 днів після тейкер-комісії, без відсотків позики (`missing`); не чиститься. [Зміни](changes/2026-12-27-margin-signal-scanner.md) |
| 50 | таблиця `book_wall_open`, ключ `(venue, symbol, ts, side, price)`, `WITHOUT ROWID` | колектор стін (`collector/book_walls.py`, `TRADEDESK_COLLECT_BOOK_WALLS_ENABLED`), разом із рядком `book_depth_minute` | відкриті стіни (`WallTracker.open`) у стані книги рядка хвилини з тим самим `ts`: `open_ms`, `size_open`, `size_max`, `size_now` (монети), `threshold`, `dist_now` (частка від mid), `gaps`; кількість рядків = `walls_bid + walls_ask`. Стан — перше оновлення книги всередині хвилини, тож без підглядання хвилину `ts` читати від `ts + 60 с`. Щохвилини (виміряно ≈ 2–8 МБ/добу, поріг переходу на 5 хв — 30 МБ); знімок і рядок хвилини пишуться однією транзакцією (знімок під `SAVEPOINT`), тож убитий процес лишає обидва або жодного; хвилина, вже записана попереднім процесом, лишає його стіни; збій запису знімка не зупиняє стіни й рядки хвилин, прогін закінчується помилкою з причиною. Рядок хвилини без рядків знімка буває у трьох випадках: збій запису знімка (видно як помилку джоба), **кожна хвилина до міграції 50** (таблиця починається з першої хвилини після деплою) і **хвилина деплою**, якщо старий код уже записав її рядок глибини, а новий процес стартував у тій самій хвилині; останні два помилки джоба не дають. Чистка за `ts`: `TRADEDESK_RETENTION_BOOK_WALL_OPEN_DAYS` (0 — не чиститься, типово; [зміни п. 635](changes/2026-12-29-book-wall-open-retention.md)). П. 634 постійної картки, [зміни](changes/2026-12-29-book-walls-open-snapshot.md) |
| 51 | стовпець `book_wall_open.state_ms INTEGER` | колектор стін (`collector/book_walls.py`) | час біржі (unix мс) стану книги, у якому прочитано рядок: той самий `ts_ms`, що пішов у `WallTracker.on_book` для оновлення, яке дало рядок `book_depth_minute` (у межах `[ts · 1000, ts · 1000 + 60 000)`). Без підглядання рядок можна читати від `state_ms`, а не від `ts + 60 с`. Рядки до міграції 51 — `NULL` (для них лишається правило `ts + 60 с`). П. 637 постійної картки, [зміни](changes/2026-12-29-book-wall-open-state-ms.md) |
| 52 | таблиці `hip4_snapshot`, ключ `(ts, outcome)`, і `hip4_candle`, ключ `(underlying, open_ms)`, обидві `WITHOUT ROWID` | колектор `hip4` (`collector/hip4.py`, `TRADEDESK_COLLECT_HIP4_ENABLED`) | кожні 1800 с рядок на кожну recurring `priceBinary` 1d HIP-4: `expiry_ms`, `target` (USD), обидві книги окремо (`yes_*` / `no_*`: best bid / ask як частка виплати 1, Σ px·sz у ±5 п. п. від mid, 3 найкращі рівні на бік у JSON, `*_time_ms`), `mark` перпа базового активу, `deribit_*` (експірація, `deribit_ts` — unix с читання книги опціонів Deribit з `evidence.fetched_at`, forward, IV на страйку, `covered`, `deribit_prob` — ризик-нейтральна P(S > target) до експірації HIP-4 тим самим методом, що в `polymarket_options_gap`: `pm_gap.model_probability(kind="above")`, Breeden-Litzenberger з нахилом смайлу; `deribit_prob_flat` — проста N(d2) при IV страйку, лише для порівняння; лише BTC, ETH), `missing` (JSON із причинами: що не прочиталось, те NULL, рядок пишеться все одно; кривий запис у відповіді біржі — теж причина в `missing`, а не падіння прогону; зламаний збір однієї серії — `missing.row`). `hip4_candle` — 1m-свічка перпа о 05:50 UTC, одна на добу й актив, береться не раніше ніж через 90 с після закриття хвилини (записана свічка більше не перечитується). Не чистяться. П. 660 постійної картки, [зміни](changes/2026-12-31-hip4-collect.md) |

## Як додати провайдера

1. `providers/<name>.py`: клас з методами, що повертають `Fetched(data, evidence)`. HTTP тільки через `core.http.Http`, щоб діяли ліміти, ретраї, кеш і health.
2. Підключити в `runtime.py` з власним rate-limit.
3. Мок-транспорт і тести в `tests/` (реальний зразок відповіді в `tests/fixtures/`).

## Як додати інструмент

1. Функція в `tools/<domain>.py` усередині `register(server, rt)`. Параметри через `Annotated[..., Field(description=…)]`, опис англійською (модель краще вибирає інструмент).
2. `b = Builder()`; виклики провайдерів через `await b.guard(...)`; наприкінці `b.build(data)`.
3. Не кидати винятки назовні: помилка йде у `missing`.
4. Додати до `EXPECTED_TOOLS` у `tests/test_server.py` і тест на поведінку при збої.

## Деплой: «працює, поки я сплю»

Mac засинає, тому для автономної роботи потрібна постійно ввімкнена машина.

| Варіант | Плюси | Мінуси |
|---|---|---|
| **VPS (Hetzner/DigitalOcean, ~5 €/міс)** | дешево, повний контроль, SQLite на диску | потрібно налаштувати Docker і TLS |
| Fly.io / Railway | простий деплой із git | вартість росте з диском і CPU, ліміти на IP |
| Mac, що не засинає | безкоштовно | вимкнений ноутбук або мережа вбивають збір даних |

Рекомендація: **VPS + Docker + Caddy (TLS) + доступ через Tailscale або Cloudflare Tunnel з авторизацією**. Сервер стартує в режимі `streamable-http`. Bearer-токени є (`http_auth.py`, `TRADEDESK_HTTP_BEARER_TOKEN`), але без TLS, ролей і лімітів на клієнта (Фаза 6) сервер слухає лише `127.0.0.1` і в публічний інтернет не відкривається.

Фонові задачі виконуються в тому самому процесі (asyncio): збирач знімків, WebSocket-збирач ліквідацій, рушій алертів. Алерти йдуть у Telegram-бот (потрібен токен бота).

Логи йдуть лише в stderr (у stdio-режимі stdout зайнятий протоколом MCP). За замовчуванням — текстовий рядок `час рівень логер: повідомлення`. `TRADEDESK_LOG_FORMAT=json` (у `/etc/tradedesk-mcp.env`, бо `deploy/features.env` такої назви не приймає) перемикає на один JSON-об'єкт на рядок (`src/tradedesk/logfmt.py`): `ts` (UTC ISO), `level`, `logger`, `msg`, для збою завдання колектора ще `job` і `error`, для винятку — `exc` (traceback рядком); не-ASCII без екранування. Інші поля `extra` і змінні оточення в рядок не потрапляють, текст проходить той самий `redact`, що й `system_health`. У режимі HTTP логи uvicorn теж ідуть у JSON. Читати: `journalctl -u tradedesk-mcp -o cat | jq -R 'fromjson? | select(.job)'`.

## Ухвалені й відкриті рішення

- Хостинг — **вирішено:** сервер Contabo, служби systemd, доступ лише по SSH; HTTP-режим слухає `127.0.0.1` (`docs/AGENTS.md` → «Запуск»).
- Канал алертів — **вирішено:** Telegram (`TelegramChannel` вмикається, коли задано `TELEGRAM_BOT_TOKEN` і `TELEGRAM_CHAT_ID`).
- IBKR — **відкладено** за рішенням власника (див. [ADR 0006](adr/0006-no-ibkr-for-now.md)).
- Відкрите: винесення дослідницької аналітики (модулі `analytics/`, які використовують лише `scripts/verify_*.py`) з продуктового пакета — див. `docs/BACKLOG.md`.
