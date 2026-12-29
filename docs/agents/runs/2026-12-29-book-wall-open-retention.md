Ретенція `book_wall_open` додана (типово вимкнена); `state_ms` відкладено.

**Крок:** усі пункти Savage на сьогодні заблоковані або чекають сесії NYSE (нічна звірка п. 7 за 29.12 уже є); картки власника без роботи для агентів; поповнено постійну картку — пункт 635.
**Результат:**
• `TRADEDESK_RETENTION_BOOK_WALL_OPEN_DAYS` (0 = не чистити) у `config.py`, `Store.prune`, щоденній чистці колектора й `deploy/env.example`.
• `state_ms` не робився: потрібна правка `insert_book_minutes`, яку веде гілка `agent/2026-12-29-insert-book-minutes-rollback`; у BACKLOG новий пункт «після злиття».
• Тест чистки в `tests/test_book_walls.py`; `make lint` чисто, `make test`: 14722 passed, 3 skipped.
**Критик:** C (Sonnet) — approve, блокерів нема ([рев'ю](../../reviews/2026-12-29-book-wall-open-retention.md)); зауваження: перший прогін чистки на великій таблиці довше тримає write-lock.
**Далі:** `owner`; злиття не в вікні 20:45–21:15 UTC (перезапуск колектора). Другу звірку п. 7 — після сесії NYSE.
