# 2026-12-04 — залишки рев'ю 04.12 (пункт 535)

Пункт 535 [постійної картки](../ideas/IDEA-20261102-standing-improvements.md): зауваження «не блокує» з рев'ю C 04.12 одним кроком.

- **Парсери ліквідацій** (`providers/liquidations.py`, Bybit, OKX, Binance; [рев'ю](../reviews/2026-12-04-liq-parsers-bounds.md), пп. 1–2): час `true` (JSON bool) раніше ставав `int(True) = 1` мс, тобто рядком із `ts = 0` (1970 рік). Тепер такий рядок пропускається. У Binance це стосується й запасного `E`. Порожній символ `""` теж дає пропуск. В OKX порожній `instId` і так відсікає `okx_contract_specs`, але парсер більше не покладається на це. Коректні повідомлення розбираються як раніше (`T = false` у Binance, як і `T = 0`, і далі бере `E`). Тест `test_parse_drops_bool_timestamp_and_empty_symbol`.
- **`scripts/check_collection_coverage.py`** ([рев'ю](../reviews/2026-12-04-collection-coverage.md), останнє зауваження): `_print` падав із `TypeError`, коли частка `None` (0 очікуваних хвилин). Тепер друкує `n/a`. Те саме виправлено для `connected_share` (жодної повної години журналу) і `ok_share`, бо там така сама вада. Тест `test_print_shows_n_a_when_nothing_was_expected`.
- **Опис `liquidations_history`** ([рев'ю](../reviews/2026-12-04-liq-step-scope.md), п. 1): assert на «measured on BTC and ETH only» уже є в main (`tests/test_coinalyze_exchanges.py`, `test_descriptions_state_usd_conversion_and_exchanges`). Нічого не змінено.
- **Докстринг `underlying_of`** ([рев'ю](../reviews/2026-12-04-positions-risk-dated-binance.md), п. 1): двозначне речення вже переписали раніше, але нова редакція казала, що `ETHBTC_261226` «не цієї форми». Насправді форма та сама, просто BTC не є злитою котирувальною валютою. Змінено лише текст, код без змін.
- **BACKLOG, сито стратегій** ([рев'ю](../reviews/2026-12-04-backlog-stale-531.md), п. 2): крок 4 (боти Bybit) позначено зробленим, як у [картці](../ideas/IDEA-20261024-strategy-sieve.md). Відкриті кроки 3б і 5 дописано так, як їх сформульовано в картці.

Перевірка: `uv run pytest -q tests/test_liquidations.py tests/test_collection_coverage.py tests/test_positions.py`, `make lint`.
