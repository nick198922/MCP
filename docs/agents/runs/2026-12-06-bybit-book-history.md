Провайдер історії стакана Bybit готовий, критик C схвалив, `make lint` і `make test` зелені (13074 passed, 3 skipped).

**Крок:** p, картка `IDEA-20261206-orderbook-research`, п. 3 (провайдер найкращого безкоштовного джерела історії стакана). П. 3a (`market_liquidity_map`) уже в main, без кнопки на панелі.

**Результат:**
• Джерело Bybit перевірено вживу: `quote-saver.bycsi.com/orderbook/<linear|spot|inverse>/<SYMBOL>/<дата>_<SYMBOL>_ob<N>.data.zip`, без ключа, повний L2 (знімок + зміни ~100 мс); linear 500 рівнів 2023-01-18…2025-08-20, далі 200; спот 200 з 2025-04-29.
• Глибина мала: 200 рівнів BTC-перпа сягають лише ±0.05–0.13 % від ціни, тож ±1–5 % для BTC/ETH і далі дає лише `bookDepth`.
• Новий `providers/bybit_history.py` (`rt.bybit_history.orderbook_day`), тести, зразок у `tests/fixtures/`, розділ у `data-sources.md`.
• Падіння pm-cpi (`CODE_PATHS`) усунено: `rt.bybit_history` у `Runtime` створюється ліниво, `CODE_PATHS` не чіпали.

**Критик:** C — 4 раунди: раунд 1 (4 блокери), 2 (2), 3 (2: тест життєвого циклу й межі `every_ms`) закрито; раунд 4 — approve. Рев'ю: `docs/reviews/2026-12-06-bybit-book-history.md`. Нотатки 17–18 неблокуючі (18: прямий виклик `replay_book` з абсурдним проміжком, викликач один).

**Далі:** `owner`. Лишається п. 3a (кнопка на панелі) та п. 4 картки.
