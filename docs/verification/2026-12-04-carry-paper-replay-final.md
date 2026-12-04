# 2026-12-04 · Перевірка (а) паперового carry — ФІНАЛЬНИЙ прогін

Картка: [`IDEA-20261017-forward-paper-carry`](../ideas/IDEA-20261017-forward-paper-carry.md), розділи «Реєстрація перевірки (а)» і «Поправка після проміжного прогону». Проміжний звіт: [`2026-11-25-carry-paper-replay-interim.md`](2026-11-25-carry-paper-replay-interim.md). Реєстрацію, пороги й заморожені файли не змінено.

**Прогін запізнився приблизно на 5 днів.** Реєстрація вимагала: фінальний прогін після 29.11 16:35 UTC, а вторинний `need*` — одразу після нього, до циклу колектора 30.11 00:00 UTC. Фактично a1, a2 і `need*` запущено 04.12 між 13:50 і 14:45 UTC. Як це впливає на результат, розібрано в розділі «Запізнення».

## Підсумок

| книга | (а.1) | (а.2) | (а), головний (за реєстрацією) | (а), вторинний `need*` (exploratory, поправка після проміжного) |
|---|---|---|---|---|
| A `cc-paper` | `pass`: рішення 351/351, облік 2 668/2 668, (а.1-F) 335/335, (а.1-P) 328/328 | `incomplete`: рішення 351/351 (1.0), open / close 12/12, розбіжностей 0; покриття `need` **6/93** < 0.95 | **◯** | ✓ (`need*` 6/6; прибрано 87 символів, які рушій A виключав у кожному циклі, усі без барів) |
| B `pp-paper` | `pass`: рішення 627/627, облік 8 486/8 486, (а.1-F) 2 856/2 856, (а.1-P) 1 192/1 192 | `pass`: рішення 627/627 (1.0), open / close 49/49 (1.0), розбіжностей 0, `unexplained` 0, `not_checked` 0 | **✓** | ✓ (= головному: головний (а.2) не `incomplete`) |

- **B: (а) пройдено (✓) за реєстрацією.** Це єдиний статус, який реєстрація вважає «(а) пройдено».
- **A: головний результат ◯**, як і очікувалося після проміжного прогону (знахідка 1 там). Правило `need` рахує 87 символів без спотового ринку на Binance. Рушій A виключав їх як `no_spot` у кожному циклі, тож бари для них не завантажуються. Вторинний `need*` дає ✓, але це exploratory, і головного результату він не замінює. A вже `rejected` за (б) від 11.11, тож для A (а) — лише перевірка коректності рушія.
- Ні (а.1), ні (а.2) не знайшли жодної розбіжності в жодній книзі. SHA з розбіжністю — 0 зі 114. Дірок у сітці циклів немає.

### Абсолютні числа рішень (цикли 20.10 16:00 … 29.11 16:00 UTC, по 121 циклу `done` у кожній книзі)

| книга | open | close | hold | разом |
|---|---|---|---|---|
| A (рушій / збіг (а.2)) | 7 / 7 | 5 / 5 | 339 / 339 | 351 / 351 |
| B (рушій / збіг (а.2)) | 27 / 27 | 22 / 22 | 578 / 578 | 627 / 627 |

- Відносно проміжного прогону (107 циклів) додалося 14 циклів. A: +1 close, +36 hold; відкриттів не було, бо входи зупинено з 12.11. B: +4 open, +4 close, +66 hold.
- Відкладені позиції (hold виду «aside», лише перелік): A — 16 (MITO 23–30.10, VELODROME 28–29.10); B — 4 (IRYS 20.11 08:00 і 16:00, MOVE 29.11 08:00, INIT 29.11 16:00). `data_hold`, де бектест закрив би відкладену позицію стопом: 0 в обох книгах.
- Частка open / close у A (12 рішень) груба, тому вище наведено абсолютні числа.

## Код

- Чотири заморожені файли збігаються з комітом реєстрації `9168a553`. Blob-хеші `git rev-parse 9168a553:<шлях>` і `git hash-object <шлях>` однакові для `carry_replay.py`, `carry.py`, `carry_rules.py`, `market_data.py`. Надруковані префікси sha256 (`2089a30ce2577fe6`, `1176c8b7db3787a8`, `4b04ac8c968cee32`, `1ecbe14557ab7d69`) такі самі, як у проміжному звіті.
- Раннер `scripts/verify_carry_paper_replay.py`: sha256 `c0f2468b734d945c` (у проміжному прогоні `0278f398a4f60861`). `git diff 9168a553 -- scripts/verify_carry_paper_replay.py` (19+ / 2−) зачіпає лише дозволене:
  - імпорт `os`;
  - у `fetch_funding`: безколізійне ім'я файлу (суфікс `sha1(символ)[:10]`) і атомарний запис;
  - у `fetch_bars`: те саме, плюс порожня відповідь не кешується.
  Правило `complete is False` / `dropped_rows > 0` → `None` не змінено. Це крок (а) після проміжного звіту, коміт `b29f476e`, злитий у `main` 25.11 о 21:11 UTC (PR #1646).
- Скрипт `need*` і `carry_replay_need.py` дорівнюють коміту поправки `69adfdf9`: `git diff --stat` порожній, злито 25.11 о 21:43 UTC (PR #1647). Обидва коміти злито до будь-якого `a1/a2-1795968000000.json`.

Скорочений вивід `git diff 9168a553 -- scripts/verify_carry_paper_replay.py`:

```
+import os
@@ fetch_funding
     p = _cache_file(cache, venue, sym, "funding", since, until)
+    p = p.with_name(f"{p.stem}_{hashlib.sha1(sym.encode()).hexdigest()[:10]}.json")
-        p.write_text(json.dumps(rows))
+        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")  ...  tmp.write_text(...); tmp.replace(p) ... tmp.unlink(missing_ok=True)
@@ fetch_bars
     p = _cache_file(cache, venue, sym, "bars4h", since, until)
+    p = p.with_name(f"{p.stem}_{hashlib.sha1(sym.encode()).hexdigest()[:10]}.json")  # see fetch_funding
+        if not bars:  ... print("empty answer, not cached"); return None
-        p.write_text(json.dumps(bars))
+        (atomic write, as in fetch_funding)
```

## Команди

```
uv run python scripts/verify_carry_paper_replay.py --stage a1 --as-of-ms 1795968000000
uv run python scripts/verify_carry_paper_replay.py --stage a2 --as-of-ms 1795968000000   # у фоні, ≈ 50 хв
uv run python scripts/verify_carry_paper_replay_need.py --as-of-ms 1795968000000         # одразу після a2
```

Результати лежать у `~/.cache/tradedesk-agents/carry_replay/`: `a1-1795968000000.json`, `a2-1795968000000.json`, `need_star-1795968000000.json`. Перевірки БД (лише `mode=ro`) — у `db_integrity_check.py` і `delisted_check.py` у тій самій теці.

## (а.2): покриття і запобіжники

| | A | B |
|---|---|---|
| символів всесвіту (`syms`) | 494 | 461 |
| з funding | 494 | 457 |
| з барами | 8 | 339 |
| покриття `must` (утримувані + кандидати) | 5/5 | 317/317 |
| покриття `need` | **6/93** (< 0.95 → ◯) | 339/339 |
| funding всесвіту | 491/491 | 457/457 |
| не лістяться зараз (поза знаменниками) | MITO, PTB, VELODROME | MITO, PTB, **TOWNS**, VELODROME |
| запобіжник funding | 0/491, не порівняно 0 → `ok` | 0/914 (`binanceusdm` 0/457, `bybit` 0/457) → `ok` |
| запобіжник цін | 0/1 190, застарілих 0, не порівняно 0, не лістяться 136 → `ok` | 0/6 876, не порівняно 0, не лістяться 28 → `ok` |
| таблиця цілісності `cp_funding` (бракує / зайві / ставка інша) | 0 / 0 / 0 | 0 / 0 / 0 |
| конкуренція за слот | 0 | 0 |

- **A, `need` 6/93.** Бракує 87 символів: 86 мають `data_unavailable` (спотового `X/USDT` на Binance немає), а `XMR/USDT` дав порожню відповідь. Після виправлення кешу порожня відповідь більше не кешується («empty answer, not cached»), але покриття від цього не змінилося. 87-й надрукований рядок `unavailable` — це PTB, делістингований, поза знаменником. Причина та сама, що в проміжному прогоні: заморожене правило `need` не віднімає символи з `excluded`. Бага рушія чи фіда тут немає.
- **Колізію кешу (знахідка 2 проміжного) усунено.** Запобіжник A тепер 0/491 з відмінністю і 0 не порівняних. У проміжному прогоні була 1 нога `牛来`, порівняна з чужою історією.
- **B:** три Bybit-завантаження funding не вдалися — MITO, PTB, TOWNS, VELODROME (`bybit does not have market symbol`). Усі чотири символи не лістяться, тож вони поза знаменниками.
- **Ліміти.** Була одна подія `rate_limited`: Bybit, бари `Q/USDT:USDT`, `retCode 10006`. Далі за реєстрацією пауза 300 с і повтор, після якого прогін пішов далі. Другої події не було, `(a.2) stopped: None`. Обрізаних читань 0, повторного запуску не знадобилося.
- **Час:** a2 тривав ≈ 50 хв (A 1 620 с, B 1 312 с, з них 300 с пауза). Пік RSS 759 МБ. Тихе вікно 00 / 08 / 16 UTC прогін не перетнув: запуск о ≈ 13:50, кінець о ≈ 14:42 UTC.

## Вторинний результат `need*` (exploratory, поправка після проміжного прогону)

| книга | головний (а.2) | головний (а) | `need` головний / відтворений | завжди в `excluded` | `need*` | прибрано з барами | вторинний (а.2) | вторинний (а) |
|---|---|---|---|---|---|---|---|---|
| A | incomplete | ◯ | 6/93 / 6/93 | 165 | 6/6 (1.0) | 0 | pass | ✓ |
| B | pass | ✓ | 339/339 / 339/339 | 63 | 339/339 (1.0) | 0 | pass | ✓ |

- Відтворення `need`, `must` і funding всесвіту збігається з головним JSON (`reconstruction problems none`). Отже, правило «розбіжність відтворення → вторинний = головний» не спрацювало, і вторинний результат обчислено.
- A: єдина причина `incomplete` у головному — рівно рядок `funding + bars for 6/93 of the symbols that can matter`. З `need` прибрано 87 символів, і всі вони без барів.
- Межа цієї звірки (п. 6 поправки): порівнюються лічильники й `lacking`, а не самі множини.

## Запізнення (≈ 5 днів): як воно впливає на результат

Реєстрація просила запустити `need*` до 30.11 00:00 UTC. Причина: між `--stage a2` і `need*` колектор міг додати в `cp_funding` новий символ або біржа могла делістингувати символ. Тоді відтворення розійшлося б, і вторинний результат дорівнював би головному. Фактично прогін запізнився, і з того часу `cp_funding` виріс. Що з цього випливає (БД відкрито лише `mode=ro`, `db_integrity_check.py`):

- **Рядки `cp_funding` з `ts` ≤ 25.11 16:00 цілі, ретроспективних записів у `cp_log` немає.**
  - `cp_cycle`: в обох книгах 121 цикл `done` від 20.10 16:00 до 29.11 16:00, по одному `params_hash` (`3f98b18a034a` / `d4a432aa9367`).
  - Останній цикл ≤ `as_of` завершився 29.11 о 16:10 (A) і 16:16 (B) UTC. Після `as_of` по 14 циклів у книзі, до 04.12 08:00.
  - `cp_log`: рядків циклів ≤ `as_of`, записаних після першого рядка пізнішого циклу (за `id`), — 0 в обох книгах. Ретроспективних записів у журнал немає.
  - `cp_funding` з `ts` ≤ 25.11 16:00 зараз має 115 880 / 494 символи (Binance) і 106 769 / 461 (Bybit). Це рівно лічильники `counts-1795968000000.json` від 25.11 19:02 UTC: старі рядки не додавалися й не видалялися.
  - До `as_of`: 125 593 рядки (Binance) і 116 687 (Bybit). Загалом зараз 137 918 і 128 221; приріст — це виплати після `as_of`.
  - Символів, що з'явилися в `cp_funding` лише після `as_of`, — 0 на обох біржах.
- **Рядки з (25.11 16:00; `as_of`] могли бути дописані після `as_of`.** Для них бази порівняння немає. Реєстрація прямо називає такий механізм: `reload_from` після `funding_payment_missing`. У B два такі відкладання припали на останню добу: MOVE 29.11 08:00 та INIT 29.11 16:00 (`payment_gap`). Нині `missing_in_engine` 0, тобто виплати, яких рушію бракувало на момент рішення, тепер у `cp_funding` є (для INIT їх майже напевно дописано після 16:35, запланованого часу прогону). Прогін у строк, імовірно, показав би 1–2 ноги з такою відмінністю. Отже, запізнення могло зробити таблицю цілісності й (а.1-F/P) лише чистішими. На вердикт це не впливає: 2/914 ≈ 0.2 % при порозі запобіжника 2 %, а рішення (а.2) на завантажених даних збіглися.
- **Чого не видно.** `cp_funding` пишеться через `INSERT OR REPLACE` без часу запису, тому перезапис **ставки** старого рядка після 30.11 непомітний. Проте (а.1-F/P) і таблиця цілісності (а.2) дають 0 відмінностей між записами рушія, нинішнім `cp_funding` і заново завантаженою історією бірж. Перезапис став би помітний, якби не збігався з біржею.
- **Головний результат.**
  - (а.1) і запобіжники читають лише дані ≤ `as_of` і вікно до останнього рішення + 1 год, тож приріст `cp_funding` після `as_of` у них не входить.
  - Історію бірж завантажено на 5 днів пізніше. Якби біржа переписала історію, це було б помітно як відмінність, а відмінностей 0.
  - **Лістинги:** `listed_now` рахується на момент a2 (04.12). У B порівняно з проміжним прогоном додався TOWNS. Але його funding в `cp_funding` на обох біржах закінчився 27.11 о 08:00, і рушій B виключав його як `no_second_venue` у 7 останніх циклах (з 27.11 16:00), тобто до `as_of`. TOWNS був кандидатом B у 6 циклах (до 27.11 00:00), позицій не мав. Отже, Bybit, найімовірніше, не лістив TOWNS і 29.11 о 16:35. Тоді прогін у строк дав би той самий знаменник, але довести це заднім числом не можна.
  - Якби TOWNS 29.11 ще лістився, він увійшов би в знаменники (`must`, запобіжники funding і цін) та в ранжування (а.2) у 6 циклах. Цей прогін TOWNS не перевіряє: його Bybit-історії немає, рішень по TOWNS 0 з обох боків. Чи змінило б це ✓ B, невідомо. Це шлях, яким запізнення могло змінити головний вердикт B.
- **Вторинний результат.** a2 і `need*` запущено в одному сеансі з різницею в кілька хвилин, тож мета «без змін між a2 і `need*`» виконана. Відтворення збіглося, і вторинний результат пораховано. Порушено лише календарну умову «до 30.11 00:00».

## Що (а) не перевіряє

- **Правильність відкладання позицій** (`funding_gap_issue`, `funding_history_incomplete`): множину відкладених беруть із прапорців рушія, кожне відкладання лише перелічено (A 16, B 4).
- **Фільтри всесвіту** (`excluded`): у (а.2) вони беруться як дані. Це критерій (е). Для A це означає, що 87 символів `no_spot` у (а.2) не перевірено.
- **Помилки всередині спільних функцій правил** (`carry_step` / `spread_step`, `_Leg`, `_Market`): рушій і бектест ділять цей код, тож (а) таку помилку не впіймає. Її покриває тест еквівалентності `tests/test_carry_paper_engine.py`.
- **Витрати й виконання.** Не перевіряє ні фактичні витрати проти модельних (критерій (б)), ні імпакт стакана, ні заповнення. Облік у (а.1) звіряє модельні `costs_usd` / `fees` з правилами, а не з ринком.
- **Чи правий сам бектест.** Це окреме питання: +76 % перп–перп не відтворюється, на повній історії Bybit −8.7 %, `2026-10-17-paper-carry-bench`. Не перевіряє (а) і розподіл P&L чи утримання проти бектесту (критерії (в), (г)).
- **Символи, які біржа зараз не лістить.** Їхні ціни поза запобіжником цін: A 136, а це обидві позиції A на MITO і VELODROME; B 28. Funding-ноги цих символів поза запобіжником funding.
- **A після 12.11:** входів немає (`entries_stopped`), тож 339 з 351 рішень A — hold.

## Що це означає і чого не означає для Q-20261126-2 (carry B)

- **Означає.** На 121 циклі (20.10 … 29.11) рушій B виконував зареєстровані правила так само, як бектест-код на тих самих даних. Збіглися всі 627 рішень (27 відкриттів, 22 закриття, 578 hold) і всі 8 486 чисел обліку. Фід funding і цін не відрізняється від заново завантаженої історії бірж: 0/914 ніг, 0/6 876 цін. Тобто відкриття, закриття й модельний облік B не спотворені багом рушія чи фіда **у межах того, що перевіряє (а)** (див. «Що (а) не перевіряє»).
- **Не означає.** Питання Q-20261126-2 стоїть через критерій (б): фактичні витрати 1.51–1.54 × модельних при порозі 1.5, надлишок дає Bybit-нога через імпакт на $2 000. Цієї величини (а) не вимірює й не пояснює. ✓ за (а) не робить (б) пройденим, не є аргументом «за» чи «проти» зупинки нових входів і не говорить, чи є в B перевага. Рішення лишається за власником.

## Вердикт на чекпоінті 30.11

Не закривається. «Узгоджено з бектестом» вимагає всіх перевірних критеріїв (а)–(є). У B (б) не пройдено (Q-20261126-2 відкрите), а (д) на 26.11 був 89 % при порозі 95 % (`docs/QUESTIONS.md`). (а) — лише один із критеріїв.

## Сирий вивід

Вивід скорочено: прибрано рядки прогресу, 87 рядків `bars binance <X>/USDT: data_unavailable` і повтори переліку `aside` (він уже наведено вище).

```
A: replayed {'done': 121} in 1.1 s, rss 185 MB
B: replayed {'done': 121} in 4.7 s, rss 222 MB
A: 494 symbols, window 2026-10-11 16:00 .. 2026-11-29 17:05, listed now 822, rss 222 MB
  bars binance XMR/USDT: empty answer, not cached
  guards: funding legs 0/491 differ (not compared 0), by venue binanceusdm 0/491 = 0.0 (not compared 0) -> ok -> ok; prices 0/1190 differ (not compared 0) -> ok
B: 461 symbols, window 2026-10-11 16:00 .. 2026-11-29 17:05, listed now 711, rss 573 MB
  funding bybit MITO/USDT:USDT: data_unavailable: bybit does not have market symbol MITO/USDT:USDT
  funding bybit PTB/USDT:USDT: data_unavailable: bybit does not have market symbol PTB/USDT:USDT
  funding bybit TOWNS/USDT:USDT: data_unavailable: bybit does not have market symbol TOWNS/USDT:USDT
  funding bybit VELODROME/USDT:USDT: data_unavailable: bybit does not have market symbol VELODROME/USDT:USDT
  bars bybit Q/USDT:USDT: rate_limited: bybit {"retCode":10006,"retMsg":"Too many visits. Exceeded the API Rate Limit.",...}
  rate limit (bybit: ...): pausing 300 s, the next one stops (a.2)
  guards: funding legs 0/914 differ (not compared 0), by venue binanceusdm 0/457 = 0.0 (not compared 0) -> ok, bybit 0/457 = 0.0 (not compared 0) -> ok -> ok; prices 0/6876 differ (not compared 0) -> ok

| book | cycles | decisions matched | accounting matched | APR vs cp_funding | payments vs cp_funding | (a.1) |
|---|---|---|---|---|---|---|
| A cc-paper | {'done': 121} | 351/351 | 2668/2668 | 335/335 (exempt {}) | 328/328 (exempt {}) | pass |
| B pp-paper | {'done': 121} | 627/627 | 8486/8486 | 2856/2856 (exempt {}) | 1192/1192 (exempt {}) | pass |

A by action: {'open': [7, 7], 'hold': [339, 339], 'close': [5, 5]}; unverifiable: []
  grid holes []; aside 16 (list in --out); cycles after the stop date without the flag: 0
  git SHAs with a mismatch: 0 of 114
  mismatches by kind {}

B by action: {'open': [27, 27], 'hold': [578, 578], 'close': [22, 22]}; unverifiable: []
  grid holes []; aside 4 (list in --out); cycles after the stop date without the flag: 0
    aside 2026-11-20 08:00 IRYS/USDT:USDT funding_payment_missing detail=payment_gap gap_cycles=1
    aside 2026-11-20 16:00 IRYS/USDT:USDT funding_payment_missing detail=payment_gap gap_cycles=2
    aside 2026-11-29 08:00 MOVE/USDT:USDT funding_payment_missing detail=payment_gap gap_cycles=1
    aside 2026-11-29 16:00 INIT/USDT:USDT funding_payment_missing detail=payment_gap gap_cycles=1
  git SHAs with a mismatch: 0 of 114
  mismatches by kind {}

sha256 carry_replay.py 2089a30ce2577fe6, verify_carry_paper_replay.py c0f2468b734d945c, carry.py 1176c8b7db3787a8, carry_rules.py 4b04ac8c968cee32, market_data.py 1ecbe14557ab7d69; (a.2) stopped: None
caveat: (a.2) 'funding' variant: a symbol without a recorded candidate gets its APR from cp_funding as stored NOW (INSERT OR REPLACE, no write time), not as the engine saw it at t.
| book | decisions matched (rate) | open/close matched (rate) | divergences by class | skipped cycles | (a.2) | (a) |
|---|---|---|---|---|---|---|
| A cc-paper | 351/351 (1.0) | 12/12 (1.0) | {} | 0 | incomplete | ◯ |
| B pp-paper | 627/627 (1.0) | 49/49 (1.0) | {} | 0 | pass | ✓ |

A: by action [n, matched] {'open': [7, 7], 'close': [5, 5], 'hold': [339, 339]}; incomplete: ['funding + bars for 6/93 of the symbols that can matter']
  symbols 494, with funding 494, with bars 8, 1620 s
  coverage must 5/5, need 6/93, universe funding 491/491; delisted now ['MITO/USDT:USDT', 'PTB/USDT:USDT', 'VELODROME/USDT:USDT']
  cp_funding vs download: 491 legs in the window, compared 491, not compared 0, not listed 3; missing in engine 0, extra 0, rate differs 0; worst []
  GUARD funding: legs with a difference 0/491 = 0.0 (max 0.02) pooled -> ok; by venue binanceusdm 0/491 = 0.0 (not compared 0) -> ok -> ok
  GUARD prices: recorded 1190, compared 1190, differ 0 (stale 0), not compared 0 (no bars 0, no bar at t 0), not listed 136: share 0.0 (max 0.01) -> ok; worst []
  slot competition {'rows': 0, 'several_roots': 0}; data_hold where the backtest would have STOPPED the set-aside position: 0 []

B: by action [n, matched] {'open': [27, 27], 'close': [22, 22], 'hold': [578, 578]}; incomplete: None
  symbols 461, with funding 457, with bars 339, 1312 s
  coverage must 317/317, need 339/339, universe funding 457/457; delisted now ['MITO/USDT:USDT', 'PTB/USDT:USDT', 'TOWNS/USDT:USDT', 'VELODROME/USDT:USDT']
  cp_funding vs download: 914 legs in the window, compared 914, not compared 0, not listed 8; missing in engine 0, extra 0, rate differs 0; worst []
  GUARD funding: legs with a difference 0/914 = 0.0 (max 0.02) pooled -> ok; by venue binanceusdm 0/457 = 0.0 (not compared 0) -> ok, bybit 0/457 = 0.0 (not compared 0) -> ok -> ok
  GUARD prices: recorded 6876, compared 6876, differ 0 (stale 0), not compared 0 (no bars 0, no bar at t 0), not listed 28: share 0.0 (max 0.01) -> ok; worst []
  slot competition {'rows': 0, 'several_roots': 0}; data_hold where the backtest would have STOPPED the set-aside position: 0 []

full result: ~/.cache/tradedesk-agents/carry_replay/a2-1795968000000.json (rss 759 MB)
```

`need*`:

```
secondary need* (exploratory: amendment after the interim run (need*), not the main result); main a2 a2-1795968000000.json; as-of 2026-11-29 16:00; legacy names False; sha256 {'verify_carry_paper_replay_need.py': '6a92aa732294', 'carry_replay_need.py': '36034dbb0f5c'}
| book | main (a.2) | main (a) | need (main) | need (rebuilt) | always excluded | need* | removed with bars | secondary (a.2) | secondary (a) |
| A | incomplete | ◯ | 6/93 | 6/93 | 165 | 6/6 (1.0) | 0 | pass | ✓ |
| B | pass | ✓ | 339/339 | 339/339 | 63 | 339/339 (1.0) | 0 | pass | ✓ |
A: main incomplete reasons ['funding + bars for 6/93 of the symbols that can matter']; reconstruction problems none; removed from need 87 (with bars [], without 87); need* lacking []; secondary: need coverage was the only reason; need* >= 0.95
B: main incomplete reasons None; reconstruction problems none; removed from need 0 (with bars [], without 0); need* lacking []; secondary: the main (a.2) is not incomplete
```

Перевірка БД (`db_integrity_check.py`, скорочено):

```
cc-paper: done 121 (2026-10-20 16:00 .. 2026-11-29 16:00), max finished 2026-11-29 16:10, params_hash [3f98b18a034a], after as_of 14 (last 2026-12-04 08:00),
          cp_log<=as_of close 5 event 26 funding 586 mark 323 side 24; written after a later cycle's first row 0; positions opened 7, closed by as_of 5
pp-paper: done 121, max finished 2026-11-29 16:16, params_hash [d4a432aa9367], after as_of 14,
          cp_log<=as_of close 22 event 19 funding 3795 mark 574 side 98; written after a later cycle's first row 0; positions opened 27, closed by as_of 22
cp_funding binanceusdm: ts<=25.11 16:00 now 115880/494 (= counts file of 25.11); ts<=as_of 125593/494; all now 137918/494; symbols only after as_of 0
cp_funding bybit:       ts<=25.11 16:00 now 106769/461 (= counts file of 25.11); ts<=as_of 116687/461; all now 128221/461; symbols only after as_of 0
TOWNS/USDT:USDT: cp_funding last 2026-11-27 08:00 on both venues; B candidate in 6 cycles (last 2026-11-27 00:00), excluded no_second_venue 7, no positions
```
