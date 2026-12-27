**Крок:** усі пункти `IDEA-20261219-savage-system` заблоковані (п. 3 — Q-20261209-1, п. 7 за вихідні вже закрито, п. 8 — власник, п. 9 — <30 угод); узято п. 2 картки `IDEA-20261227-savage-margin-shorts` (позики, історія).

**Результат:**
• Попередня реєстрація п. 2 записана в картці до будь-яких метрик (D−1 без lookahead, 5 контролів на подію, AUC ≥ 0.65 і нижня межа CI > 0.55, Bonferroni на 3 ознаки).
• Код: `analytics/savage_margin_borrow.py`, `scripts/verify_savage_margin_borrow_history.py`, 2 файли тестів. Метрики не рахувались.
• Смок (лише лічба): 448 подій на 221 день; 407 покрито (183 монети), 32 без файлу CoinGlass; прогнозний MDE 0.055.
• `make lint` ок; `make test`: 14518 passed, 1 флейк за часом (`test_journal_review_many_rows…` під xdist), окремо проходить.

**Критик:** не залучався (реєстрація; критик B — після повного прогону).

**Далі:** `continue` — наступний запуск: `uv run python scripts/verify_savage_margin_borrow_history.py --run --no-net`, звіт, критик B. Нових питань немає.
