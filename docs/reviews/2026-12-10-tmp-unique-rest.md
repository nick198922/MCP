# Рев'ю: tmp-unique-rest (пункт 603, BACKLOG рядок 328)

Режим C, незакомічений diff `scripts/` (24 файли) + `tests/test_tmp_unique_rest.py` + `docs/changes/2026-12-10-tmp-unique-rest.md`.

**Вердикт: approve.** Блокерів немає; нижче чотири неблокуючі зауваження.

## Що перевірено сам

- `make lint`: чисто (ruff check і format). F401 / F821 чисті, отже прибрані імпорти `os` справді не використовуються, а лишені потрібні.
- `tests/test_tmp_unique_rest.py`: 53 passed. Суміжні тести (`test_coinglass_pull`, `test_spot_book_fold_script`, `test_verify_spot_book_recon`, `test_x_backfill`, `test_demo_vs_backtest`, `test_macro_digest_script`, `test_forward_scripts`, `test_network_boundary`, `test_channel_watch`): 191 passed. Повний набір не запускав.
- Байти без змін: я порівняв кожен запис зі старим кодом по diff. Кодування (`encoding=`), `json.dumps`-параметри (пробіли чи compact, `ensure_ascii`, `indent`) і `mkdir` збережені. `replace_text` викликає `Path.write_text`, як і раніше. Тест порівнює байти з еталоном для кожного з 16 текстових записувачів, у них є юнікод і сирі байти.
- Прибирання при збої: `replace_text` та ручні `try/except BaseException: unlink(missing_ok); raise` стоять скрізь, де є `unique_tmp`. Тест є для `tg_send.write_env` (підміна `os.replace`) і для розпаковки бекапу в `traders_report`.
- `tg_send.write_env`: `os.open(tmp, ..., 0o600)` збережено, тож файл з токеном має 0600 від створення. Тест перевіряє `S_IMODE == 0o600`. При збої temp з токеном видаляється, старий файл цілий. Токен ні в імені, ні в винятку не з'являється: ім'я це `<stem>.<PID>.<n>.tmp`. Імпорт `common_helpers` лише всередині функції, надсилачі нічого нового не імпортують.
- Фільтри `.part`: `verify_put_skew.load_snapshots` (рядок 253) і `stage0_condor_forward` (рядок 81) відкидають імена, що закінчуються на `.part`. Нове ім'я дня `<день>.json.<PID>.<n>.part` закінчується на `.part`, тож його не буде пораховано. Тест перевіряє це для gz і не-gz. Інших `glob("*.json*")` у `scripts/` і `src/` нема. Решта glob'ів (`*.json`, `*.json.gz`, `*.csv`, `*.sqlite.gz`) з суфіксом `.tmp` не збігається.
- Заморожені за хешем: цей diff не зачіпає жодного такого файлу.
  - `verify_carry_paper_replay*.py`: не чіпали (діффа немає), а у змінній-описі це сказано.
  - `verify_smart_money_slice1.CODE_FILES` хешує `verify_smart_money_slice1.py`, `common_helpers.py` і три модулі `analytics/`. `common_helpers.py` не змінено (`git status` його не показує). `verify_smart_money.py` у цьому переліку немає, його правка безпечна.
  - Реєстраційний хеш `verify_pm_yes_calibration.registration_hash` береться з розділу картки, а не з коду. Хеші розділів макро-карток (`verify_macro_*`) теж від тексту картки.
  - Хеші файлів зі скриптів (`pm_cpi_forward`, `verify_pm_cpi_step0`, `verify_ws_ipv4`, `verify_carry_paper_replay_need`) стосуються файлів, яких diff не торкається.
  - Правка скриптів `verify_put_skew`, `verify_s14_1d_branch`, `verify_macro_*`, `verify_risk_overlay`, `verify_gex_taker_flow` змінює їхній код після реєстрації. Але ніде в `docs/ideas`, `docs/verification` чи скриптах хеш цих файлів не зафіксовано (Grep по `code_sha256`, `sha256`, «заморож» поруч з їхніми іменами порожній). Зміна стосується лише запису кешу, не обчислень.
- Інваріанти CLAUDE.md: у `scripts/` немає ні нового мережевого коду, ні ордерів, ні ключів; `src/` не змінено. Запис `docs/changes/` є.
- Три класи (стан і запис файлів):
  1. Некоректний вхід: `unique_tmp` бере `p.stem`, тож нестандартні імена (`oi.json.gz` -> `oi.json.<PID>.<n>.tmp`) працюють. Порожній `p.suffix` у `wr`/`_write` не ламає, бо суфікс тимчасового файлу задається явно (`.tmp` / `.part`). Нестандартних символів у шляхах немає (імена з коду).
  2. Час і рестарти: `BaseException` ловить `KeyboardInterrupt`, `CancelledError`; запис лишається атомарним (`replace` в одній теці). Див. зауваження 1 про SIGKILL.
  3. Старий стан: старі `*.tmp` / `*.part` від попередніх версій нові версії не читають і не чіпають; на правильність це не впливає. `tmp.rename(dst)` змінено на `tmp.replace(dst)` (на POSIX ідентично, на існуючому dst замість помилки перезапише, що безпечно: перед цим перевірено `not dst.exists()`).
- Ослаблених тестів немає: у diff змінено лише `tests/test_tmp_unique_rest.py` (новий файл), чужі `assert` не видалено.

## Блокери

Немає.

## Неблокуючі зауваження

1. Після `kill -9` / OOM тимчасовий файл з унікальним іменем більше ніхто не перезапише: раніше спільне `.part` / `.tmp` затиралося наступним запуском. Найбільше це стосується розпаковки бекапу в `traders_report.open_db` і `verify_smart_money.open_db` (багатогігабайтна копія SQLite) та `coinglass_pull.save`. Розумно додати в одну з ближчих партій підмітання застарілих `*.<PID>.<n>.part|tmp` (наприклад за mtime старше доби) або згадати це в `docs/changes`. Те саме стосується вже злитих записувачів із пункту 602, тож це загальна властивість `unique_tmp`.
2. Імена для файлів з однаковим stem, але різними розширеннями (`a.json`, `a.csv`) отримують тимчасові `a.<PID>.<n>.tmp`; колізії виключає лічильник, а не stem, тож це лише про читабельність (при розборі сиріт видно, чий це файл за суфіксом, лише для `.part`). Нічого міняти не треба.
3. `test_no_shared_temp_name_left` перевіряє підрядки в коді (`'with_suffix(".tmp")'` тощо), тому він крихкий до переформатування, але помилково зелений не буде: швидше навпаки. `test_inline_writers_use_the_helpers` так само дивиться на текст `macro_digest.py` і `verify_gex_taker_flow.py`. Для цих двох записувачів поведінкового тесту немає (вони всередині `main()` та мережевого кроку); прийнятно, але зміна форматування рядка зламає тест без зміни поведінки.
4. У `tg_send.write_env` імпорт у тілі функції з `# noqa: PLC0415`. Працює, бо директорія `scripts/` у `sys.path` для всіх викликачів (проходять тести); якщо хтось імпортуватиме `tg_send` із `src/` без цього шляху, `write_env` впаде з `ImportError`. Зараз такого виклику в `src/` немає (`grep` по `src/` лише згадки в документації/рядках).
