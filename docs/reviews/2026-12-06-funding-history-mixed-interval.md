# Рев'ю: `perps_funding_history` при зміні інтервалу funding (4 год <-> 1 год)

Режим C (код). Дата: 2026-12-06. Об'єкт: незакомічена зміна (analytics/derivatives.py, tools/perps.py, tests/test_funding_mixed_interval.py, фікстура BIGTIME, docs/changes, README, BACKLOG/HANDOFF).

## Вердикт: approve

Блокерів немає. Нижче дрібні зауваження (не блокують).

## Що перевірено особисто

- `make lint`: ruff check і format --check чисті.
- `tests/test_funding_mixed_interval.py`: 8 passed.
- Суміжні тести, що зачіпають `summarise_funding_history` / `perps_funding_history` (test_analytics, test_tool_failure_extra_14, test_review_leftovers_nonfinite, test_tool_desc_audit, test_review_leftovers_2, test_analytics_forward_inputs, test_derivatives_probability_invariants, test_tools_provider_outage, test_coinalyze_history, test_tools_envelope_shape, test_hl_coin_case, test_pagination, test_funding_spread_hl, test_current_funding_intervals, test_unknown_args): 526 passed. `tests/test_server.py` окремо до кінця не дочекався (перший запуск пішов у фон); його координатор прожене у повному `make test`.
- Інваріанти CLAUDE.md:
  - `funding_cadences` і зміни в `summarise_funding_history` чисті, без I/O, час не потрібен.
  - Одиниці незмінні: ставки за інтервал як десяткові дроби, carry і latest APR прості дроби, інтервали в годинах.
  - Інструмент не кидає виняток: нове лише `b.warn(...)` і додаткове поле у рядку.
  - Мережі в тестах немає (FakeEx, `make_transports`).
- Фікстура `binance_funding_history_BIGTIME_2026-12-06.json`: лише `timestamp` і `fundingRate`, джерело й дата в шапці, секретів немає.

## Логіка каденції

- Проміжки округлюються до чверті години (джитер мс), інтервал визнається після 3 однакових проміжків поспіль. Пропущена виплата (подвійний проміжок) і одинокий 2-год проміжок на перемиканні 1 -> 4 не стають інтервалом. Перевірено кодом і тестами.
- Злиття сусідніх однакових значень (`out[-1] != gaps[i]`) правильне: коротка пропущена ділянка між двома 4-год ділянками не дає `[4, 4]`.
- Крайні випадки: порожній ряд повертає `{"count": 0}` до розрахунку; один платіж дає `cadences == []`, `mixed == False`, `interval_hours` з fallback `detect_interval_hours`, `latest_interval = interval_hours`; ряд з двох проміжків дає `[]`. Усе покрито тестами (`funding_cadences([])`, `[T0]`, `four[:3]`).
- Однорежимні символи без змін: `mixed == False`, тоді `interval_hours` береться з `detect_interval_hours`, `first_interval = interval_hours`, формули carry і latest APR ті самі (тест `test_summary_regular_series_unchanged`, carry з `rel=1e-12`). Єдина різниця для них: нове поле `intervals_hours` (`[8.0]`).
- Hyperliquid передає `interval_hours=1.0`: `mixed` завжди `False`, значення зберігається (є перевірка в тесті).
- Перенесення розрахунку `latest_interval` вище за carry не міняє результату для не-змішаних рядів.

## Зауваження (низька серйозність)

1. Низька. Якщо ряд починається з короткої ділянки (менше 3 однакових проміжків) іншого інтервалу, `cadences[0]` не збігається з реальним початковим інтервалом, і доповнення carry перед першою виплатою буде неточним. Ефект: один інтервал із десятків-сотень платежів, на carry майже непомітний. Виправлення не потрібне; за бажання, взяти перший проміжок ряду напряму.
2. Низька. Статистики за ставками (mean/stdev/min/max, 7d/30d, z-score, перцентиль) лишаються змішаними через різні періоди; це лише попередження. Це чесно сказано в описі інструмента, у docstring і в `docs/changes`. Нормалізацію до ставки за годину можна винести окремим пунктом BACKLOG, якщо z-score по змішаних символах знадобиться для рішень.
3. Косметика. Рядок docstring у `summarise_funding_history` довший за решту (ruff це пропускає); можна переформатувати.

## Документація

- `docs/changes/2026-12-06-funding-history-mixed-interval.md` є, описує підтверджене й непідтверджене чітко; опис інструмента англійською оновлено, README змінено.
- Скоуп вузький: нічого зайвого поза funding-history.
