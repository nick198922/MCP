# 2026-12-04 — годинний funding Coinalyze звірено з виплатами Binance

Пункт 538 картки [IDEA-20261102-standing-improvements](../ideas/IDEA-20261102-standing-improvements.md); BACKLOG «Coinalyze, лишок кроку 4», (в); [звірка](../verification/2026-12-04-coinalyze-hourly-funding.md).

- Звірка: BTC і ETH `.A`, 30 днів (04.11–04.12), 721 годинний бар на символ без пропусків. Бар години виплати закривається ставкою виплати Binance (90/90 на символ), решта барів повторює останню виплачену ставку з пласким OHLC (630/630), наступної ставки наперед не видно; `open` бару виплати несе попередню ставку приблизно в половині випадків.
- `perps_funding_history(source="coinalyze", interval="hourly")`: попередження «hourly bar semantics are not verified» замінено на виміряне: mean / stdev / z-score по годинних close — часово зважені повтори (8-годинна ставка рахується 8 разів), `intervals` і `gaps` рахують години, не виплати, не база для carry; символи з 4 / 1-годинним funding не перевірено. Опис інструмента — те саме коротко; у денному попередженні «hourly bars not checked» прибрано.
- Нове: `scripts/verify_coinalyze_hourly_funding.py` (бере збережені відповіді інструмента як аргументи, Binance — через `build_server()`, `--out`), чисті функції `settlement_hours` і `hourly_funding_check` у `analytics/coinalyze_recon.py`, урізаний живий зразок `tests/fixtures/coinalyze_funding_btc_hourly_binance_2026-12-04.json` і тести (мс-зсув міток, відкритий бар, неповне перше вікно, пропущена година, бар без збігу).
- Не перевірено: Bybit `.6`, інші монети, старіші вікна.
