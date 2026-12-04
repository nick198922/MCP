# 2026-12-04 — longdated: описові горизонти 90 і 7 діб без повних угод пишуть UNMEASURED

Пункт 545 [IDEA-20261102-standing-improvements](../ideas/IDEA-20261102-standing-improvements.md); зауваження 2 з [рев'ю](../reviews/2026-12-04-pm-trades-forward-guard.md).

- `scripts/verify_pm_longdated_tail_no.py`, `stage0`: на горизонтах 90 і 7 діб, якщо відповідь `/trades` є не для всіх ринків префільтра (файл з `error` або файлу нема), звіт пише «UNMEASURED: /trades answer for N of M prescreened markets» і не показує `trades fetched`, свіжі принти, хвіст і кількість подій. Раніше частковий збій `--stage trades --h 90 7` (v1 `/trades` віддає HTTP 410) давав занижені числа, що читалися як справжні. Повний збій угод (коли історію цін отримано) теж тепер UNMEASURED замість «trades not fetched for this horizon».
- Горизонт 30 діб, пороги, ворота й зареєстрований розділ картки не змінено: там і далі зупинка з пункту 541.
- Тести: `tests/test_pm_trades_forward_guard.py` (нічого не отримано, `error` + відсутній файл, частково; і повний набір відповідей, де числа лишаються).
