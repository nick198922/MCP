# Рев'ю: scripts/disk_report.py (пункт 589)

Вердикт: **request changes** (два блокуючі дефекти класу «некоректний вхід», обидва виправляються кількома рядками).

Перевірено сам: `make lint` (чисто), `uv run pytest -q tests/test_disk_report.py` (16 passed), прочитано весь скрипт і тести, два проби на tmp-дереві.

## Знахідки

1. **BLOCKING. `--out` падає з трейсбеком на не-UTF-8 імені файлу.** Проба: файл `\xff\xfe.bin` у `~/.cache/tradedesk-agents` (на Linux ім'я дає `str` із surrogateescape). `--top` виводить імена найбільших дітей, `a.out.write_text(text, encoding="utf-8")` кидає `UnicodeEncodeError` (не `OSError`), тому `except OSError` не ловить; результат: `EXC UnicodeEncodeError 'utf-8' codec can't encode characters ... surrogates not allowed`. Це порушує заявлене «never raises» і ламає щоденний звіт. Виправлення: у `measure` робити `c.name.encode("utf-8", "backslashreplace").decode()` (або `errors="replace"` при записі й виводі) і ловити `UnicodeError` разом з `OSError`; додати тест з байтовим іменем (`os.fsencode`).

2. **BLOCKING. Необроблений `OSError` під час ітерації `os.scandir` у `_tree`.** `for e in it:` стоїть всередині `with it:`, але поза `try`; `readdir` може кинути `OSError` (EIO, ESTALE, мережева ФС) посеред переліку. Виняток піднімається через `measure` → `collect` → `main` (захищений лише `doctor_line`). Те саме для циклу в `measure` для не-`OSError` винятків. Виправлення: обгорнути ітерацію в `try/except OSError: bad += 1`, зберігши вже пораховане (нижня межа). Не відтворював (потрібна відмовна ФС), висновок із читання коду; тест можна зробити через `monkeypatch` на `os.scandir` з ітератором, що кидає.

3. Non-blocking. `du` без `-x`: обхід перетинає точки монтування всередині тек (напр. окремий том під `/var/lib/tradedesk-mcp`), що завищить «частку тек» відносно диска `/`. Додати порівняння `st_dev` з коренем або згадати в докстрингу.

4. Non-blocking. `measure` робить `realpath` цілі: якщо ціль сама символьне посилання, рахується його призначення (може збігтися з іншою ціллю й бути пораховане двічі в `summary_line`). Для поточних шляхів не актуально; тестом не покрито.

## Перевірені аспекти без зауважень

- Жодних видалень, мережі, ключів; пишеться лише `--out`.
- Символьні посилання не слідуються (`follow_symlinks=False`, `is_dir(follow_symlinks=False)`), цикл-симлінк рахується як запис і тест це перевіряє (оцінка перевищила б межу при слідуванні). Обхід ітеративний (стек), глибина не ризикує рекурсією.
- Підрахунок як у `du`: блоки `st_blocks*512`, власний блок кожної теки рахується рівно один раз (кореневий у `measure`, піддерев у `_tree`, не двічі), жорсткі посилання один раз через `seen` (shared по цілі). Тест на hardlink має межу, яка впала б при подвійному рахуванні.
- Поріг: `used/(used+free)` з `shutil.disk_usage` відповідає `df` (used = total − bfree, free = bavail); `>=` 80 %, `None` не попереджає; тести на 79.9/80/95/None і на нульовий знаменник.
- Інваріанти часу: `now` параметр, UTC-aware. Тести змістовні (tmp_path, root-skip для chmod, відновлення прав у `finally`).
- Документ `docs/changes/2026-12-09-disk-report.md` є й відповідає коду; підключення до лікаря чесно винесено в BACKLOG.

## Повторне рев'ю

Вердикт: **approve**.

Перевірено сам: `make lint` (чисто), `uv run pytest -q tests/test_disk_report.py` (18 passed, було 16), прочитано виправлені місця в скрипті й обидва нові тести.

1. Знахідка 1 (не-UTF-8 ім'я): виправлено. `_printable` (`os.fsencode(name).decode("utf-8", "backslashreplace")`) застосовано до шляху цілі та імен дітей у `measure`; у `main` перед виводом і записом `--out` весь текст проходить `encode("utf-8", "backslashreplace")`, тож залишкові сурогати (наприклад із `--mount`) теж не кидають. Тест `test_non_utf8_name_does_not_break_out` створює справжній файл `\xff\xfe.bin` через `os.fsencode`, перевіряє `--out` (вміст дорівнює stdout, є `\xff\xfe.bin`) і `--json`; пропускається лише якщо ФС відхиляє такі імена.
2. Знахідка 2 (`OSError` посеред `scandir`): виправлено. Ітерація в `_tree` обгорнута `try/except OSError`, `bad += 1`, раніше пораховане зберігається як нижня межа. Тест `test_readdir_error_mid_listing_gives_a_lower_bound` через `monkeypatch` на `os.scandir` віддає один запис і кидає EIO: перевіряє `error is None`, `unreadable == 1`, `files == 2`, `bytes >= 80_000`, префікс `>= `.
3. Регресій немає: решта тестів (hardlink, цикл-симлінк, права, поріг, `--out`) проходить; жодної перевірки не видалено й не послаблено.
4. Залишок, non-blocking: `list(it)` у `measure` для самого кореня цілі при EIO дає `n/a` з причиною (а не нижню межу). Це чесний результат, не збій. Знахідки 3 (`st_dev`/`-x`) і 4 (симлінк-ціль) з першого рев'ю лишаються non-blocking, не змінювались.
