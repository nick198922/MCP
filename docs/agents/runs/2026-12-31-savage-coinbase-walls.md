Coinbase повернуто в стіни спота (Savage п. 18), критик схвалив.

**Крок:** фокус Savage, п. 18 (розробник → критик C); п. 16 і 17 стоять у відкладених гілках.
**Результат:**
• `CoinbaseSequence` рве з'єднання на зіпсованому `l2_data` (як OKX), спільний розбір з `parse_coinbase`; 15 нових тестів падали на старому коді.
• `coinbase` повернуто в `TRADEDESK_COLLECT_BOOK_WALLS_VENUES`; тиждень `collector_health` показуватиме `book_walls:coinbase` як `low` — очікувано.
• Оновлено закріплений тест `test_collector_health.py` під новий список бірж.
• `make lint` і `make test` (14900 passed) — зелені; живий потік 40 с: 0 розривів.
**Критик:** approve ([рев'ю](../../reviews/2026-12-31-savage-coinbase-walls.md)); зауваження — подвійний розбір (CPU), `RecursionError` у `_ws_consume` занесено в BACKLOG.
**Далі:** `owner`. Після злиття й рестарту служби наступний прогін перевіряє в БД, що в `book_depth_minute` є рядки `coinbase`, і дописує це в п. 18 (пункт не закрито).
