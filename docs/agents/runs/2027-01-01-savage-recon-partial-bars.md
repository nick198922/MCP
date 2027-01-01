**Крок:** поповнення `IDEA-20261102-standing-improvements` (п. 670): Savage п. 7 за 01.01 уже в гілці day20, решта пунктів чекає дат, власника чи сесії.
**Результат:**
• `scripts/savage_daily_recon.py`: збій `ProviderError` посеред пагінації більше не губить отримані 1m-бари; звіт має `market TRUNCATED`, JSON — `market.truncated`.
• `NEW_EVENTS` при обрізці лишається `yes (market data truncated)`; збій на першій сторінці — як раніше.
• `make lint` чисто, `make test`: 15037 passed, 3 skipped (мій прогін).
**Критик:** C — request changes (`new_events` не враховував обрізку; тест був несправжній) → виправлено, 38 тестів файла проходять; повторного рев'ю не було, перевірив сам.
**Далі:** `owner`. Нових питань нема.
