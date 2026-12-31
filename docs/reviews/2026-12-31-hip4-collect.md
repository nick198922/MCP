# Рев'ю C: мінімальний збір HIP-4 (пункт 660, схема 52)

**Вердикт: request changes.** Три блокери: ймовірність Deribit рахується не тим методом, що в `polymarket_options_gap` (на живому смайлі різниця до 5–6 п. п.); кривий рядок у відповіді біржі валить увесь прогін, а не одну серію; свічку 05:50 можна записати недоформованою, і вона лишиться назавжди. Міграцію 52 ще не злито, тому зараз будь-які зміни таблиці нічого не коштують. Після злиття змінити її вже не вийде.

Предмет рев'ю: незакомічені зміни робочого дерева (15 змінених файлів і 3 нові: `src/tradedesk/collector/hip4.py`, `tests/test_hip4_collect.py`, `docs/changes/2026-12-31-hip4-collect.md`). Специфікація — пункт 660 картки `IDEA-20261102-standing-improvements.md`.

## Що я перевірив сам

- `make lint` — чисто.
- `pytest tests/test_hip4_collect.py tests/test_hip4.py tests/test_collector_health.py tests/test_json_cells_guard.py tests/test_features.py tests/test_collector.py tests/test_store.py tests/test_scheduler_fixed_rate.py` — 106 passed.
- Схема 52: на `origin/main` стоїть `SCHEMA_VERSION = 51`. `git log --remotes -S "SCHEMA_VERSION = 52"` порожній, тобто жодна віддалена гілка номер 52 не займає. Тест міграції з v51 є.
- Інваріанти:
  - мережа йде лише через `Hyperliquid._info` (`outcome_meta`, `outcome_book`, `candles`, `asset_contexts`) і `rt.deribit.book_summary`;
  - нові функції в `analytics/hip4.py` чисті, час передається параметром;
  - `aclose()` і повторний прогін покриває тест;
  - прапорець з префіксом `TRADEDESK_COLLECT_` дозволений (`allowed(...)` у тесті), рядок `=1` є в `deploy/features.env`;
  - цикл `pm_gap` не зачеплено;
  - ордерного коду й секретів немає;
  - це не MCP-інструмент, тож правило «інструмент не кидає» тут не діє: джоб кидає лише тоді, коли серій нема, і scheduler це фіксує (тест є).
- Ослаблені тести: у `tests/` прибрано один рядок, регулярний вираз імені джоба `[a-z_]+` → `[a-z0-9_]+`. Він ловить більше імен, тобто перевірка стала суворішою, а не слабшою. Інших вилучених `assert` немає.
- Вибір експірації Deribit: `pick_expiry` бере першу експірацію не раніше 06:00, а це 08:00 того самого дня. Форвард і IV беруться з неї, τ рахується до 06:00 HIP-4. Різниця у 2 год для форварду мізерна, вибір правильний і збігається з карткою hip4 («різниця 2 год враховується через T»). Щодо самої формули ймовірності див. п. 1.
- Пробу на криві вхідні дані (`/tmp/critic_hip4_probe/probe.py`) і живе порівняння формул (`/tmp/critic_hip4_probe/skew.py`) запускав сам, результати нижче.

## Знахідки

### 1. БЛОКЕР. `deribit_prob` — це N(d2) при IV страйку, а не skew-adjusted ймовірність з `polymarket_options_gap`; втрату не відновити

І картка hip4 (крок 1), і пункт 660 вимагають digital «з Deribit-смайлу (як у `polymarket_options_gap`)». Цей інструмент іде через `collector/pm_gap.scan_gaps` → `analytics/pm_gap.model_probability(kind="above")` → `probability.prob_above`, тобто Breeden-Litzenberger з нахилом смайлу. `analytics/hip4.deribit_digital` натомість рахує `digital_above(F, K, iv(K), τ)`. Docstring це визнає: «ignores the skew slope».

Живий прогін 31.12 (BTC і ETH, експірація Deribit 01.01 08:00, до 06:00 лишалося 8.8 год) показує різницю BL − N(d2):

| moneyness | BTC, п. п. | ETH, п. п. |
|---|---|---|
| −1.5 % | +4.17 | +5.58 |
| −0.5 % | +2.82 | +3.29 |
| +0.5 % | −3.48 | −3.41 |
| +1.5 % | −5.19 | −4.00 |
| +3 % | −2.89 | −2.62 |

Це в 2–3 рази більше за спред книги HIP-4 (у зразку 0.322 / 0.338, тобто 1.6 п. п.). Різниця вимірюється тим самим числом, яке має виміряти H2 картки hip4: розривом між HIP-4 і Deribit. До того ж таблиця зберігає лише одну IV на страйку. Історичних ланцюжків Deribit у нас нема, тож правильне число потім уже не порахувати.

**Виправлення.** `deribit_prob = model_probability(smile, "above", target, now_s, expiry_s)["prob"]` — та сама функція, що в `polymarket_options_gap`. Якщо N(d2) потрібна для порівняння, писати її окремим стовпцем (наприклад, `deribit_prob_flat`), поки міграція 52 не злита. Додати тест на смайлі з нахилом: збережене значення дорівнює `model_probability` і відрізняється від N(d2). Поточний тест має плаский смайл, на якому обидві формули збігаються, тому цієї помилки не ловить. Оновити коментар схеми, ARCHITECTURE і docs/changes.

### 2. БЛОКЕР. Кривий запис у відповіді біржі валить увесь прогін, хоча специфікація каже «збій однієї серії не зриває решту»

`_fetch` ловить лише `ProviderError`, а розбір і запис кидають інші винятки. Проба (`probe.py`) на чинному коді:

| Вхід (недовірений) | Результат |
|---|---|
| `outcomeMeta`: `outcome: -1` у будь-якому записі з `class:` | `ValueError` з `recurring_series` → `encoding`; джоб падає на кожному прогоні, доки запис у лістингу, і не пише **жодної** серії |
| `targetPrice: 1e400` (→ inf) у серії BTC/ETH | проходить `daily_binaries` (`inf > 0`), далі `deribit_digital` кидає `ValueError: math domain error` ще до запису, і втрачаються всі 4 рядки |
| `outcome` ≥ 2^63 або `l2Book.time` ≥ 2^63 | `OverflowError` в `executemany`; втрачається вся пачка, включно з добрими рядками |
| `metaAndAssetCtxs`: елемент `universe` чи ctx не є dict, або без `name` | `AttributeError` / `KeyError` з `parse_asset_contexts`, а не `ProviderError` → прогін падає до запису |
| Deribit `result` — список з не-dict або dict замість списку | `AttributeError` з `build_chain` → прогін падає до запису |
| `outcome: true` | приймається як ціле: `#10`, рядок з `outcome = 1` може зіткнутися зі справжньою серією 1 |
| `px: "inf"` у книзі | `yes_bid = inf`, у `yes_levels` пишеться нестандартний JSON `Infinity` |

**Виправлення:**

- (а) У `daily_binaries` (або в `recurring_series`) пропускати `outcome`, якщо це bool, якщо воно < 0 або ≥ 2^59 (encoding `10·o+1` тоді влазить у SQLite INTEGER і не кидає), а також нескінченний `target`.
- (б) Розбір контекстів (`asset_contexts`) і ланцюжка Deribit (`build_chain` / `build_smile` / `deribit_digital`) обгорнути так, щоб `TypeError / KeyError / AttributeError / IndexError / ValueError / OverflowError` йшли в `missing` (`mark`, `deribit`) так само, як `ProviderError`.
- (в) У `_book` ставити `time_ms` лише при `0 ≤ t < 2^63`, а нескінченні ціни й обсяги перетворювати на NULL (або відкидати рівень у `top_levels`).
- (г) Як останню страховку збирати кожну серію в `try/except Exception` з `missing["row"]`, щоб запис ішов навіть тоді, коли збір окремої серії зламався.
- Тест: кожен рядок цієї таблиці дає записані рядки для решти серій, а для ушкодженої — рядок або причину в лозі.

### 3. БЛОКЕР. Свічку 05:50 можна записати недоформованою, і вона лишиться назавжди

`last_candle_open` вважає хвилину закритою рівно в момент `t + 60 000 ≤ now_ms` за годинником колектора. `insert_hip4_candle` — це `INSERT OR IGNORE` («the first one stored for a minute is kept»), і `hip4_candle_has` більше ніколи не запитує свічку. Тож якщо годинник сервера трохи випереджає HL, або в мить запиту блок HL з останніми угодами 05:50:59 ще не агрегований у `candleSnapshot`, у таблицю потрапить незакрита свічка (неповні `close`, `high`, `low`, `volume`). Виправити її потім неможливо.

Прогони йдуть сіткою по 1800 с від старту служби, а фаза сітки після кожного рестарту довільна. Тож тут ідеться не про «неможливо», а про «рідко». Свічка — це якраз той рядок, з яким звірятимуть розрахунок о 06:00.

**Виправлення:** запас після закриття, наприклад `t + 2 * MINUTE_MS <= now_ms` (HL зберігає 1m-свічки тисячами, тож запізнення нічого не коштує), і тест на межі (`+119 999` → вчорашня, `+120 000` → сьогоднішня).

### 4. Не блокує. Час читання Deribit не зберігається

У рядку є `ts` (старт прогону) і `*_time_ms` книг HL. Деталі Deribit читаються раз на валюту до циклу серій, з кешу з TTL 10 с, і їхній час не пишеться ніде. `pm_gap` для тієї самої задачі зберігає `surface_ts` і відсіює за `max_quote_skew_s = 60`. Зараз розсинхрон — це секунди, тому прогону це не блокує. Але поки міграція 52 не злита, стовпець `deribit_ts` (з `evidence.fetched_at`) коштує один рядок, а потім — нову міграцію. Раджу додати разом з п. 1.

### 5. Не блокує. Вікно між 06:00 і лістингом наступної серії

Якщо після 06:00 HL виставляє наступну денну серію не одразу, прогони в цьому вікні кидають `RuntimeError` («no current priceBinary 1d series»), і `system_health` покаже це як збої. Дані не губляться, бо збирати в цей час нічого. Перевірити за першу добу після запуску. Якщо збої щоденні, подати їх як очікувані (повернути 0 з записом у лог, коли `outcomeMeta` відповів, але має лише прострочені серії).

### 6. Не блокує. Тихе відсіювання серій і жорсткий перелік у health

`_TICKER = [A-Z0-9]{1,12}` мовчки відкидає денну серію на тікер з малою літерою (як `kPEPE` у HL), навіть без рядка в лозі. Раджу писати `log.info` при пропуску `priceBinary 1d`. `Spec("hip4", groups=("BTC","ETH","SOL","HYPE"))` — це перелік, зафіксований на 31.12: нова серія в health не з'явиться, а знята виглядатиме як дірка. У `note` це сказано, але треба пам'ятати під час читання health.

## Класи, які я пропускав найчастіше (EVALS.md)

1. **Екстремальний або кривий вхід на сусідніх шляхах.** Запустив пробу `probe.py` по `recurring_series` / `daily_binaries`, `deribit_digital`, `parse_asset_contexts`, `build_chain` і `insert_hip4_snapshot`. Знайдено п. 2 (блокер). `top_levels` і `pick_candle` з кривими рівнями та `None` покриті тестами автора. `hip4_rows` з глибоким JSON внесено в `test_json_cells_guard` (RecursionError → None).
2. **Час і рестарти.**
   - Знімок пишеться одним `executemany` в одному `_write()`, тому вбитий процес лишає або всю пачку, або нічого.
   - Свічка пишеться після знімка. Якщо процес убито між ними, свічку буде запитано наступним прогоном (`hip4_candle_has`, тест `test_candle_failure_is_logged_and_retried`).
   - Повтор у ту саму секунду: `INSERT OR IGNORE` за `(ts, outcome)`.
   - Межа UTC-доби в `last_candle_open` (`now_ms // DAY_MS`) перевірена тестом.
   - Межа закриття хвилини — п. 3 (блокер).
   - Тривалість прогону (≈ 12 запитів при 5 req/s) набагато менша за 1800 с, дрейфу немає.
3. **Старий стан і нова логіка.** Таблиці нові (`CREATE TABLE IF NOT EXISTS`), старих рядків немає, міграція 51 → 52 перевірена тестом. Номер 52 не зайнятий на `origin/main` і у віддалених гілках. Інші таблиці не зачеплено.

## Що зробити розробнику

1. Виправити п. 1–3 у цій самій міграції 52 (вона не злита) з тестами, описаними вище. Бажано також додати `deribit_ts` (п. 4).
2. Оновити коментар схеми, рядок 52 в `docs/ARCHITECTURE.md` і `docs/changes/2026-12-31-hip4-collect.md`: метод ймовірності, нові стовпці, захист від кривих даних, запас для свічки.
3. Повторити живий прогін на тимчасовій БД і записати BTC/ETH `deribit_prob` поруч із N(d2).

## Re-review (31.12, після раунду виправлень)

**Вердикт: approve.** Блокери 1–3 виправлено в тій самій міграції 52, з тестами, які впали б на старому коді. Міграцію 52 досі ніхто не зайняв: на `origin/main` стоїть `SCHEMA_VERSION = 51`, а `git log --remotes -S "SCHEMA_VERSION = 52"` порожній.

### Що перевірив сам

- `make lint` — чисто.
- `pytest -n auto tests/test_hip4_collect.py tests/test_hip4.py tests/test_collector_health.py tests/test_json_cells_guard.py tests/test_features.py tests/test_collector.py tests/test_store.py tests/test_scheduler_fixed_rate.py tests/test_pm_gap.py` — 168 passed.
- Ослаблені тести: `git diff -U0 -- tests/` не прибирає жодного `assert`. Єдиний змінений рядок — регулярний вираз `[a-z_]+` → `[a-z0-9_]+` (про нього див. вище: перевірка стала суворішою).
- Повторив пробу `/tmp/critic_hip4_probe/probe.py`. Результати нижче, по пунктах.

### Пункти первинного рев'ю

1. **Виправлено.** `analytics/hip4.deribit_digital` тепер викликає `pm_gap.model_probability(smile, "above", strike, now_s, expiry_s)`, тобто ту саму функцію, що й `polymarket_options_gap`. N(d2) пишеться окремо в `deribit_prob_flat`. Тест `test_deribit_digital_on_a_sloped_smile_is_the_pm_gap_probability` на скошеному смайлі перевіряє дві речі: значення дорівнює `model_probability` і відрізняється від N(d2) більш ніж на 0.5 п. п. Тест `test_stored_digital_is_the_skew_aware_pm_gap_probability` перевіряє те саме для значення, записаного в БД. Плаский смайл лишився як аналітичний еталон (0.1855). Коментар схеми, рядок 52 в ARCHITECTURE і docs/changes оновлено. Живий прогін 21:21 UTC у docs/changes дає BTC 0.0134 проти 0.0321 на цілі +4 %. Знак і порядок величини збігаються з моєю таблицею (+3 %: −2.9 п. п.).
2. **Виправлено.** Пройшов пробу рядок за рядком:
   - `outcome` −1 / `True` / 10^30 / 2^59 і `targetPrice` 1e400 / `inf` відсіюються в `recurring_series` / `daily_binaries` (`_outcome_id`, `math.isfinite`). `ValueError` з `encoding` більше немає.
   - `deribit_digital` на `inf` / `nan` / −1 повертає None і не кидає.
   - Кривий `metaAndAssetCtxs` і кривий Deribit `result` у самому парсері кидають, як і раніше (проба). Але колектор ловить це в `_fetch` (кортеж `MALFORMED`) і в `_deribit` (обгортка `build_chain`), і причина йде в `missing`. Тести: `test_malformed_asset_contexts_go_to_missing`, `test_malformed_deribit_book_goes_to_missing`.
   - `l2Book.time` ≥ 2^63 у `_book` стає NULL (`test_out_of_range_book_time_is_null_and_the_batch_is_kept`).
   - `px: "inf"` / `sz: "Infinity"` `_levels` відкидає, JSON лишається стандартним (`test_infinite_price_level_is_left_out_and_json_stays_standard`).
   - Остання страховка: `try/except Exception` навколо збору кожної серії з `missing.row` (`test_one_broken_series_keeps_its_row_and_the_others`).
   - `insert_hip4_snapshot` відкидає рядок із `outcome` поза діапазоном INTEGER і не валить пачку. Проба: «huge outcome → inserted 1».
3. **Виправлено.** `last_candle_open` чекає `MINUTE_MS + CANDLE_SETTLE_MS` (90 с після закриття хвилини). Межу +149 999 / +150 000 мс перевіряють і чиста функція, і джоб (`test_candle_is_read_only_90_s_after_its_minute_closed`). Я пропонував 120 с, але 90 с достатньо. Для `pick_candle` додано перевірку цін (додатні й скінченні) і `trades` < 2^63.
4. **Виправлено.** Стовпець `deribit_ts` береться з `evidence.fetched_at` через `_fetched_ts`, і криве значення там стає NULL.
5. **Без змін, не блокує.** У вікні між 06:00 і лістингом наступної серії джоб і далі кидає `RuntimeError`. Як і раніше, це треба перевірити за першу добу роботи.
6. **Частково, не блокує.** `_log_skipped` тепер пише `log.info` з id серій `priceBinary 1d`, пропущених через кривий underlying, expiry чи target. Перелік груп у health жорсткий, як і було, і це сказано в `note`.

### Залишкові зауваження (не блокують)

7. **Не блокує, показано, що не досяжно.** Проба на `Store` напряму все ще дає `OverflowError` при `yes_time_ms = 10^20` і записує `Infinity` у `yes_levels`, якщо подати `inf`. Сховище перевіряє лише `outcome`. Через колектор це не досяжно:
   - `*_time_ms` обмежено в `_book`;
   - `expiry_ms` дає `parse_stamp` за форматом `%Y%m%d-%H%M`, тобто рік не більше 9999;
   - `deribit_ts` бере час з `datetime`, а `deribit_covered` — це `int(bool)`;
   - `trades` обмежено в `pick_candle`;
   - нескінченні рівні відкидає `_levels`.

   Інших записувачів у `hip4_snapshot` немає. Якщо з'явиться другий, перенести перевірку діапазону цілих у `insert_hip4_snapshot`.
8. **Не блокує.** `probability.prob_above` при IV = 0 може кинути `ZeroDivisionError`, а його немає в `MALFORMED`. Тоді спрацює страховка серії: рядок запишеться з книгами й `missing.row`, але без стовпців Deribit. Даних, які можна було б зберегти, при цьому не губиться: при нульовій IV їх і так нема.

### Класи, які я пропускав найчастіше (EVALS.md), повторно

1. **Екстремальний або кривий вхід.** Повторив пробу (див. п. 2 і 7). Через колектор кожен рядок моєї таблиці тепер дає запис решти серій. Це покрито тестами `test_untrusted_outcome_ids_do_not_stop_the_run`, `test_non_finite_target_drops_that_series_only_and_is_logged` і тими, що названо вище.
2. **Час і рестарти.** Межу свічки виправлено (п. 3). Знімок і далі пишеться одним `executemany` в одному `_write()`. Свічка йде після знімка: якщо крок свічки впаде, це піде в лог, а свічку буде запитано наступним прогоном. Кеш Deribit зберігає час першого читання, і саме його записує `deribit_ts`.
3. **Старий стан і нова логіка.** Таблиці нові, міграція 51 → 52 покрита тестом `test_migration_52_adds_the_tables_to_a_v51_store`. Стовпці `deribit_ts` і `deribit_prob_flat` додано в ту саму незлиту міграцію, тож старих рядків без них немає.
