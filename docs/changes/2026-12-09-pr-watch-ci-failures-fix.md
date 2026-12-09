# Сторож PR: журнал червоних CI — два виправлення (рев'ю N1, N2)

- `read_ci_failures` читає файл з `errors="replace"`. Раніше битий UTF-8 у `pr_watch_ci_failures.jsonl` давав `UnicodeDecodeError` (це не `OSError`), і падав увесь прогін сторожа разом зі злиттям PR. Тепер зіпсований рядок пропускається, а цілі рядки читаються як раніше.
- Перевірки з висновком `cancelled` (прогін зупинив новий пуш або concurrency) більше не пишуться в журнал червоних CI, тож тижневий лічильник їх не рахує. Інші стани (`failure`, `timed_out`, `action_required`, `startup_failure`) пишуться, як і раніше. Для сповіщень і перезапусків сторож і далі вважає `cancelled` збоєм: `FAILED` не змінено.
- Тести: `test_a_failures_file_with_bad_utf8_reads_its_good_lines_and_does_not_stop_the_watch`, `test_cancelled_checks_are_not_journalled_as_red_ci` (обидва падали на старому коді).
- Рев'ю: [docs/reviews/2026-12-09-pr-watch-ci-failures.md](../reviews/2026-12-09-pr-watch-ci-failures.md).
