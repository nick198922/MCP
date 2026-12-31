# S17 розриви 1h: межі вікна `missing_in` (п. 654)

- `tests/test_s17_passport_gaps.py`, `test_missing_in_counts_and_longest_run`: три межові перевірки напіввідкритого вікна `[t_in, hi)` прямо на `missing_in` (рев'ю [2026-12-30-s17-passport-gaps-b](../reviews/2026-12-30-s17-passport-gaps-b.md), зауваження 1): дірка рівно на барі `t_in` → `(1, 1)`; дірка рівно на `t_in + 24h` при `hi = t_in + 24h` → `(0, 0)`; та сама дірка при `hi = t_in + 25h` → `(1, 1)`.
- Доповнює тест п. 648 ([зміни](2026-12-30-s17-gaps-boundary-tests.md)), який перевіряв межі через `gap_table`; тепер межа зафіксована й на рівні самої функції. Код `scripts/` і `src/` не змінено; `uv run pytest -q tests/test_s17_passport_gaps.py` — 7 passed, `make lint` чисто.
