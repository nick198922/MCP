# Рев'ю: унікальне ім'я .tmp у записувачах JSON/SQLite (пункт 602)

Вердикт: **approve**. Блокерів немає.

Перевірено сам: `git diff` усіх змінених `scripts/*` і тестів, `make lint` (чисто, 6322 файли), `uv run pytest -q tests/test_json_tmp_unique.py tests/test_verify_pm_noarb_ladders.py tests/test_common_helpers.py` (162 passed).

1. **Байти результату (ок).** Кожна копія зберегла свій `json.dumps` (з пробілами; `separators` + `ensure_ascii=False` у `verify_wiki_attention`; `ensure_ascii=False` у `journal_refresh`). `channel_backfill` і `dashboard.start_journal_refresh` лишили `encoding="utf-8"`, решта кодування за замовчуванням, як і раніше. `mkdir` є рівно там, де був (`coinm_funding`, `holders_revenue`, `token_unlocks`, `usde_funding`, `wiki_attention`, `journal_refresh`, dashboard-статус), і немає там, де не було. `write_json` у common_helpers: `mkdir`, компактний JSON, `replace_text`, байти ті самі. Тест порівнює байти з еталонним `json.dumps` для кожної копії.
2. **Прибирання tmp при збої (ок).** `replace_text` ловить `BaseException`, видаляє tmp, перекидає виняток. Тест падає і на `write_text`, і на `replace`, а каталог лишається порожнім.
3. **SQLite-гілка `extract` (ок).** `unique_tmp(dst)` береться до `try`. Зовнішній `try/except BaseException` видаляє tmp, внутрішній `finally` закриває `a` і `b` до `replace`, тож rename іде по закритому файлу. Збій після запису копії лишає старий `dst` без tmp (тест через `fingerprint`). Мертвий `tmp.unlink` на початку прибрано правильно: ім'я унікальне. Сторонні `-journal`-файли SQLite зникають при `close()`.
4. **Імпорти (ок).** Скрізь, де викликається `cmn.replace_text`, `cmn` імпортовано (перевірено grep). `s13` і `settlement_lag` імпортують `replace_text` напряму. `import os` у `verify_dated_basis` прибрано, ruff F821 мовчить. Нове ім'я не збігається з глобами `*.json*` (`<stem>.<PID>.<n>.tmp/.part` не містить `.json`).
5. **Тести падали б на старому коді (ок).** `_unique` вимагає різних імен `<stem>.4242.<n>`, а старий код давав спільне `<stem>.tmp` або `<файл>.json.part`. `test_no_shared_temp_name_left` шукає старі рядки в коді. Тест `extract` перевіряє те саме для SQLite. Слабких місць у наявних тестах не знайдено: у `tests/` лише додано, видалених чи ослаблених assert немає.
6. **Обсяг (ок).** Змінено лише заявлені скрипти, `common_helpers`, два тести, `docs/changes`, а також BACKLOG, HANDOFF і картку ідей. Файли `.tmp`/`.part` в інших скриптах не чіпали й не заявляли (`coinglass_pull`, `tg_send`, `traders_report`, `verify_smart_money`, `verify_put_skew`, `spot_book_fold`, `verify_spot_book_recon`); це відкритий хвіст, а не помилка цього кроку. Бажано записати його в BACKLOG одним рядком, якщо ще не записано.

Класи, що пропускали раніше:
- Некоректний вхід на сусідніх шляхах: перевірив читанням `replace_text` (порожній текст, не-ASCII, відсутній каталог дають `FileNotFoundError` без створення каталогу, тест є).
- Час і перезапуск: tmp-файли від убитого процесу (kill -9) лишаються як `<stem>.<PID>.<n>.tmp`; їх ніхто не підбирає, але й читачі їх не бачать (глоби `*.json`). Це накопичення сміття, а не втрата даних. Той самий підхід уже прийнято в пунктах 583-584.
- Старий стан і нова логіка: формат файлів кешу не змінився, а `.tmp`/`.part` від старих запусків лишаються осиротілими й безпечними. Хешування файлів кешу немає (`sha256` в `extract` рахується з рядків).

Дрібне, не блокує: у `extract`, якщо `sqlite3.connect(tmp)` кине виняток, `a` лишиться незакритим. Так було й до змін.
