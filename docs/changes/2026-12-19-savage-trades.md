# 2026-12-19 — набір угод Savage Traderrr (картка savage-system, п. 1)

- `scripts/verify_savage_trades.py`: чиста таблиця опублікованих угод автора (`~/.cache/tradedesk-agents/savage/savage_trades.parquet`). Дублікати злито. Для кожної угоди є прапорець «оголошено до руху» за 1m-свічками її біржі (Binance Vision / REST, Bybit через ccxt; кеш по днях).
- `src/tradedesk/analytics/savage_trades.py`: чисті функції `merge_duplicates` і `move_check`. Тести `tests/test_savage_trades.py` перевіряють їх на реальному зразку 1m (`tests/fixtures/savage_trade_8ZsawhQ2_1m.json`) і на аналітичних прикладах, зокрема що свічки після поста не змінюють прапорець.
- Звіт даних `docs/verification/2026-12-19-savage-trades.md`: 164 угоди BTC, альтів 0. До руху оголошено лише 1 угоду, і то не публічним постом. Стріми ще недоступні, 14 нових знімків не розмічено.
