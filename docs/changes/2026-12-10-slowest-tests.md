# 2026-12-10 · Найповільніші тести: `test_end_too_close_to_now_is_refused` 19 → 0.1 с (пункт 605)

Пункт 605 [постійної картки](../ideas/IDEA-20261102-standing-improvements.md). Змінено лише `tests/test_spot_book_fold_script.py`. `src/` і `scripts/` не чіпав.

- **Замір** (`uv run pytest -q -n auto -m "not slow" --durations=15`): 13 671 passed, 3 skipped, 326 с. Найповільніші: `test_spot_book_fold_script::test_end_too_close_to_now_is_refused` 19.1 с, `test_test_order_check::test_plugin_runs_under_xdist` 16.2 с, `test_pm_cpi_forward::test_vrows_check_reruns…` 8.8 с, `test_pm_cpi_forward::test_code_paths_are_every_module_the_scanner_imports` 8.6 с, `test_scripts_import` 8.1 / 7.6 с, `test_clock_bombs` 7.2 с, `test_naive_datetime` 6.9 с.
- **Що змінено.** Тест перевіряє межу `--end`: 11:00 при `now` 12:30 відмова, 10:00 прийнято. Друга половина згортала 20 годин від 2026-12-07T14, і кожне завантаження чекало 1 с на файлі `.pace`, тож 19 с ішли на сон. Тепер прийнятий прогін іде на одній годині 09 → 10, межа та сама. Додано твердження, що завантажено саме годину 09. У хелпер `_run` додано параметр `start` (за замовчуванням той самий).
- **До / після** (`uv run pytest -q -n0 --durations`): тест 19.03 → 0.12 с. Сума durations файлу `test_spot_book_fold_script.py` (14 тестів): ≈ 32 → ≈ 13 с, прогін файлу після зміни 13.6 с.
- **Проби на зламаному коді** (тимчасові правки `scripts/spot_book_fold.py`, обидві скасовано, `git diff --stat` показує лише тест): `end >= latest_end` замість `>` → тест падає (`2 == 0`); `PUBLISH_LAG_H = 1` → тест падає (`1 == 2`).
- **Не чіпав, з причиною:**
  - `test_plugin_runs_under_xdist`: окремо 1.5 с, а 16 с — це навантаження повного прогону. Тест запускає pytest з `-n 2`, тобто три інтерпретатори, і в цьому його суть.
  - `test_pm_cpi_forward` (обидва): холодні підпроцеси `-I -B` — це і є перевірка. `vrows_check` уже скорочено в пункті 577.
  - `test_scripts_import`, `test_naive_datetime`: сканери, вже на `parse_once` (пункт 587). `test_clock_bombs` окремо 5.1 с, сканує `tests/` з префільтром. Там вже стековий обхід, спільного дерева з іншими сканерами немає.
  - Решта пауз `.pace` у тому ж файлі по 1–3 с: це менше 5 с на тест.
- `make lint` чисто; `tests/test_spot_book_fold_script.py`: 14 passed.
