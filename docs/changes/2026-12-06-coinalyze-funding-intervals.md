# 2026-12-06 — годинний funding Coinalyze на символах з виплатою раз на 4 год і раз на 1 год

Пункт 572 картки [IDEA-20261102-standing-improvements](../ideas/IDEA-20261102-standing-improvements.md); звірка — [docs/verification/2026-12-06-coinalyze-hourly-funding-4h-1h.md](../verification/2026-12-06-coinalyze-hourly-funding-4h-1h.md).

- `scripts/verify_coinalyze_hourly_funding.py --pick N`: сам обирає N найобіговіших USDT-перпів Binance з інтервалом 4 год і 1 год (поточний перелік біржі, не-крипто пропускає), бере відповіді Coinalyze у робочого MCP-сервісу (ключ лише там), а виплати Binance — після них, тож кеш не застаріває.
- `analytics/coinalyze_recon.py`: `pick_by_interval` (чистий вибір), у `hourly_funding_check` — розбивка `by_interval` за інтервалом, що діяв (з міток виплат, бо Binance перемикає 4 ↔ 1 год), і `close_eq_next` (чи не показує бар наступну ставку). Тести в `tests/test_coinalyze_recon.py`.
- Результат: 6 символів, 30 днів — бари виплати 1038/1038 (4 год) і 171/171 (1 год), проміжні 3096/3096, пропусків нема: поведінка та сама, що для BTC/ETH на 8 год. Виміряно лише перемикання 4 → 1 год, а 1-годинний режим покрив лише останні ≈ 1.6–3.6 доби вікна.
- `perps_funding_history` (`source="coinalyze"`, hourly): попередження й опис називають виміряне (зокрема напрям 4 → 1 год і тривалість 1-годинного відрізка) і кажуть, що при перемиканні інтервалу ряд змішує ставки за 4 год і за 1 год (mean / stdev / z-score через перемикання непорівнянні); математику не змінено. Тести в `tests/test_coinalyze_history.py`.
