# Рев'ю C: п. 674, тест «лише prev-бар» (02.01.2027)

**Вердикт: approve.**

Перевірено самостійно:

1. **Виробничий код не змінено.** `git diff --stat origin/main -- scripts src` порожній. У diff лише `tests/test_savage_daily_recon.py`, картка і файл змін.
2. **Твердження п. 674 правдиве.** Тест `test_main_prev_bar_only_is_still_market_error` уже був (п. 670). Diff лише додає перевірки, жодної не видалено чи послаблено. Картка каже те саме.
3. **Перевірки не порожні й відповідають коду.** У `scripts/savage_daily_recon.py`:
   - рядок 649: ключ `truncated` ставиться лише за умови `err and body`;
   - рядки 243–244: `error` або порожній `body` дають «market data missing»;
   - рядки 558–563: `market TRUNCATED` виводиться лише за `truncated`, а `shared bar` друкується за `prev`.

   Отже, заміна `body` на `bars` у `main` (зауваження 3 рев'ю 670) зробила б `truncated` непорожнім. Тоді впали б перевірки «немає `market TRUNCATED`», «немає ключа `truncated`» і «missing, не truncated».
4. **Запуски.** `make lint` пройшов. `uv run pytest -q tests/test_savage_daily_recon.py`: 40 passed.

Класи 1–3 (стан, час, старі дані): зміна лише в тестах, шляхів запису стану, кешу й розкладу вона не торкається, тож перевіряти нічого.

Блокерів немає. Неблокуюче: рядок тесту з `--json-out` довший за 120 символів, але `ruff format --check` його приймає.
