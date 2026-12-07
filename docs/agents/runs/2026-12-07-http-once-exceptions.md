**Крок:** p, картка `standing-improvements` (Порядок 1): усі пункти Порядку 0 заблоковані або вичерпані, поповнення — пункт 582 (BACKLOG, зауваження критика).
**Результат:**
• `Http._once` тепер перетворює `httpx.InvalidURL`, `CookieConflict`, `UnicodeEncodeError` (не-ASCII ключ у заголовку) на `ProviderError("config")` без ретраю, а `StreamError` на `network`; текст помилок очищується від секретів. Раніше ці винятки виходили з інструмента назовні (порушення інваріанта 1).
• 11 нових тестів (`tests/test_http_exceptions.py`) падають на старому коді. Мій прогін: `make lint` чистий, `make test` 13148 passed, 3 skipped.
**Критик:** C (Opus, бо `core/`): request changes (UnicodeEncodeError) → один раунд виправлень → approve ([рев'ю](../../reviews/2026-12-07-http-once-exceptions.md)).
**Чому не інше:**
• Опціонний плейбук п. 4: черга правил порожня з 15.11.
• x-traders п. 2: нових кварталів нема.
• profit-search п. 2: нових даних нема, п. 3: scout-партія була 04.12 (ліміт 7 днів).
• structural 8f/8k/8l, book-walls, pm-cpi: чекають дат.
• Експеримент «файл досвіду кванта»: після 07.12 запусків кванта ще нема.
**Далі:** `owner`.
