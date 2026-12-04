# 2026-12-04 · Сходинку Binance у ліквідаціях виміряно лише на BTC і ETH (пункт 527)

Пункт 527 [постійної картки](../ideas/IDEA-20261102-standing-improvements.md): незаблокувальні зауваження 3 і 4 [рев'ю C coinalyze-liq-comparability](../reviews/2026-12-03-coinalyze-liq-comparability.md). Поріг (2026-04-13 00:00 UTC) і логіку вікна не змінено.

- **Попередження `liquidations_history`** (`binance_step_warning`, `src/tradedesk/analytics/liquidations_agg.py`) показується для будь-якого символу; тепер у ньому сказано «measured on BTC and ETH only, other symbols were not checked». Решта фактів тексту (≈ 2026-04-13, 3.4–3.5x, не перевірено, п. 4e) та сама.
- **Докстрінг `binance_step_warning`:** дата межі приблизна (5-денні медіани), тож вікно, що починається за кілька днів після неї, попередження не отримає, хоча сходинка може лежати пізніше; дату уточнить п. 4e.
- **Опис інструмента і `README.md`:** у них «BTC і ETH» не згадувалось, і сходинка звучала як факт для всіх символів, тому додано те саме півречення («measured on BTC and ETH only» / «виміряно лише на BTC і ETH»).
- **Перевірка:** 2 нові тести в `tests/test_coinalyze_exchanges.py` (чиста функція і інструмент із символом SOL), обидва падають на старому коді; `tests/test_docs_links.py`; `make lint`.
