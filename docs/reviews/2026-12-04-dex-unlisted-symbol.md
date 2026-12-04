# Рев'ю C · 2026-12-04 · `likely_fake` = null для тікера, якого немає в списку мережі (пункт 553)

Предмет: staged-диф (`git diff --cached`): `analytics/dex.py`, `analytics/contract_risk.py` (лише докстринг), `tools/onchain.py`, `tests/test_onchain.py`, `tests/test_contract_risk.py`, README / PARITY / BACKLOG, картка постійних покращень (пункт 553), `docs/changes/2026-12-04-dex-unlisted-symbol.md`. Джерело — знахідка 2 [рев'ю C пункту 528](2026-12-04-dex-pairs-unlisted-chain.md).

## Вердикт: **approve**

Блокерів немає. Вердикти `contract_risk` не стають м'якшими. Прапорець `dex_pairs` для частини тікерів свідомо слабшає (`true` → `null`), і відповідь про це попереджає.

## Що перевірив сам

- **`contract_risk`.** `liquidity_from_pairs` бере в розрахунок лише пари з `likely_fake is False`, а `true` і `null` виключає однаково, разом із `market_cap`. Тому `liq`, `mcap` і вердикт `liquidity_to_mcap` ті самі, що й до зміни. `n_fake` і `n_unverifiable` керують лише попередженнями (обидві гілки, EVM і Solana). Змінюється текст: замість «look like fake-ticker pools» з'являється «could not be checked».
- **Покриття проти адрес.** Звірив `CANONICAL_SYMBOLS` з `CANONICAL_TOKENS` по всіх п'яти мережах (за коментарями біля адрес; самих адрес за зовнішніми джерелами не перевіряв, диф їх не змінює). solana: wSOL, USDC, USDT, WBTC, cbBTC, WETH; ethereum: WETH, USDC, USDT, WBTC, DAI; base: WETH, USDC, cbBTC; bsc: WBNB, USDT, USDC, ETH, BTCB; arbitrum: WETH, USDC, USDT, WBTC. Мапа відповідає спискам. Зайвих символів, які давали б хибний `true`, немає.
- **Логіка.** Виняток для канонічної адреси, пороги, порожній `chain` і мережі без списку не змінені. Пріоритет `true` > `null` > `false` у `parse_pair` тепер досяжний на одній парі, і тест його покриває.
- **Інваріанти.** I/O не додано, `analytics/` лишається чистим, нових винятків назовні немає. Нового інструмента немає, ордерного коду й ключів теж. Опис англійською, README, PARITY і `docs/changes/` оновлені. Сторонніх змін не бачу.
- **Тести.** Нові тести за змістом падають на старому коді (читанням: LINK на ethereum давав `true`, `CANONICAL_SYMBOLS` не існував).
- `make lint`: чисто. `tests/test_onchain.py`, `test_contract_risk.py`, `test_contract_risk_etherscan.py`, `test_server.py`: 162 passed. `test_analytics_direct_14.py`, `test_docs_tools_check.py`: 19 passed.
- **Не перевіряв:** живий виклик за LINK і DAI з нотатки змін (30 пулів).

## Чи прийнятне послаблення `true` → `null`

Так. Без канонічної адреси інструмент не може відрізнити справжній токен від підробки, тож `true` було твердженням без перевірки. `null` рахується окремим лічильником, має власне попередження («neither a fake verdict nor a sign the pool is real») і не входить у ліквідність `contract_risk`.

## Знахідки (не блокують)

1. **[Низький] Наслідок послаблення описано не повністю.** LINK, DOGE, XRP, ADA, AVAX, TRX, TON, MATIC, POL, SUI і HYPE не покриті жодним списком, тому на будь-якій названій мережі вони більше ніколи не отримають `true`. Так само «SOL» на ethereum, base, bsc і arbitrum та «BNB» поза bsc тепер дають `null`, хоча раніше давали `true`. Приклади в описі й нотатці (LINK на ethereum, USDT на base) читаються як вузький виняток. **Виправлення:** одне речення в описі `dex_pairs` і в `docs/changes/`: «tickers with no listed address on any chain (LINK, DOGE, XRP, ... HYPE) are never `true` on a named chain; the same holds for SOL outside solana and BNB outside bsc».
2. **[Низький, поза межами пункту] Нативний ETH як `0x000…0` (помічено автором у нотатці змін).** Коду не змінено, поведінка стара, але це той самий клас хибного `true` для справжнього активу. **Пропозиція:** окремий пункт картки з фікстурою живої відповіді Uniswap v4.
