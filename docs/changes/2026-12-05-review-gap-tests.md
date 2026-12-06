# 2026-12-05 — регресійні тести з «не блокує» рев'ю 561 і 555

Пункт 563 [IDEA-20261102-standing-improvements](../ideas/IDEA-20261102-standing-improvements.md). Лише тести, поведінка коду не змінюється.

- Зауваження 2 [рев'ю C пункту 561](../reviews/2026-12-05-pm-longdated-error-refetch.md): новий тест `test_pm_favorites_trades_file_skips_a_long_own_error_record` у `tests/test_common_helpers.py`. Власний кеш favorites містить довгий (> 600 байт) запис `{"error": …}` у форматі стадії `trades`, кеш calibration — цілу відповідь: `trades_file` повертає файл calibration; без нього — `None` (пару буде завантажено знову).
- Перевірка, що тест ловить ваду: з тимчасово поверненою в `common_helpers.needs_fetch` межею «файл > 600 байт — не перечитувати» тест падає (`trades_file` повертає файл з помилкою); після відновлення проходить, diff поза тестами порожній.
- Зауваження 3 [рев'ю C пункту 555](../reviews/2026-12-05-calls-entry-beyond-stop.md): тест уже є — `test_open_beyond_the_stop_analogues` у `tests/test_calls.py` (коміт 0e798b21, пункт 559) перевіряє зону з однією ціною й відкриття за стопом для лонга й шорта (`stopped_before`, вхід за ціною зони, −1R). Новий тест не додано.
