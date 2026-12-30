**Крок:** постійна картка `standing-improvements`, новий пункт 645 (усі пункти Savage і картки власника чекають даних, дати чи рішення; п. 7 за 30.12 уже в гілці `savage-daily-recon-3012-night`).

**Результат:**
• `scripts/check_collection_coverage.py`: лічильник `orphan_open_minutes` (+ `orphan_open_by_key`) — знімки `book_wall_open` без рядка `book_depth_minute`; на живих даних 0 з 6306 хвилин.
• Поле `health_as_of` і примітка, коли `--now` у минулому, а стан служби читається зі «зараз».
• `make lint` чисто, `make test` 14791 passed, 3 skipped.

**Критик:** C, approve, блокерів нема ([рев'ю](../../reviews/2026-12-30-coverage-orphan-open.md)); три неблокуючі дрібниці (майбутній `--now`, округлення `health_as_of`, слабка перевірка в тесті) — не дефекти.

**Далі:** `owner`. Питань нема.
