# Рев'ю C: застереження про пробійний вхід (пункт 564)

Дата: 2026-12-05. Обсяг: незакомічені зміни (`git diff` і `docs/changes/2026-12-05-replay-breakout-caveat.md`).

**Вердикт: request changes.** Код, правила й вердикти не змінено, нові тести правильні. Але застереження неповне, а денний трекер досі описано хибно. Усі правки лише текстові.

## Перевірено самим критиком
- `make lint` чистий. `uv run pytest -q tests/test_trade_replay.py tests/test_trader_eval.py tests/test_calls.py`: 69 passed. Повний набір не запускав.
- Diff у `src/` і `scripts/` зачіпає лише docstring. Решта: документація й два тести.
- `replay` і `evaluate_call` на прикладі «лонг від пробою 100», ринок 90, ціна до 100 не доходить: зі стопом 95 обидва дають `stopped_before`, вхід 100; зі стопом 85 обидва дають `open`, **вхід 90**.
- `trader_eval.simulate`: `author=("stop", t)` при `stop is None` повертає `author_stop` без `ret` / `ret_net`. Новий текст docstring і тест відповідають коду.
- Нові тести фіксують чинну поведінку і впадуть, якщо вона зміниться.

## Зауваження

### 1. Середня: docstring `analytics/calls.py` (рядки 14–16) хибний для пробійного заклику
«the price passed the zone and the stop before the bar» неправда: при ринку 90, зоні 100 і стопі 95 ціна зону ще не проходила. Те саме твердження щойно виправлено в `trade_replay`.

Замінити фрагмент від `* a touch bar that opens at or beyond the stop` до `later, only after a hole in the data).` включно на:

```
* a touch bar that opens at or beyond the stop (long: open <= stop; short: open >= stop) is never entered at its open.
  For a zone meant as a limit this means the price had passed the zone and the stop before the bar (on a 24/7 perp
  only the first bar of the window can do this, i.e. on the call's own day, which is not watched; later, only after a
  hole in the data). There are no stop entries: a breakout call (long on a break above the market, short mirrored) is
  read as such a limit and "touched" at once although its trigger may never have fired. With the stop between the
  market and the zone it shows as stopped_before (-1R); with the stop beyond the market it is entered at the open.
  Neither is the call's result: check such rows by hand.
```
Далі без змін: «The call counts as a resting limit …».

### 2. Середня: другий випадок пробою не описано ніде
Застереження в `trade_replay`, `calls_hourly`, README, HANDOFF і BACKLOG названо лише для стопу **між ринком і рівнем**. Якщо стоп далі за ринок (ринок 90, рівень 100, стоп 85), обидва трекери «входять» за відкриттям 90 без спрацювання тригера і рахують результат як справжню угоду. Читач вирішить, що перевіряти треба лише рядки «стоп до входу».

Виправлення:
- `trade_replay`, після «…the author's trigger never fired.»: `With the stop beyond the market (stop 85) the same call is filled at the first open (90) without any trigger.` Далі замінити «That −1 R is not the call's result» на `Neither result is the call's`.
- `scripts/calls_hourly.py`: `There is no stop-entry type: a breakout call (long on a break above the market, short on a break below) is replayed as a limit and filled at the first open without its trigger (stopped_before, -1R, if the stop lies between the market and the entry); check all breakout rows by hand.`
- `docs/calls/README.md`, застереження: додати «Якщо стоп далі за ринок (стоп 85), заклик так само "входить" за відкриттям 90 без тригера. Вручну перевіряти всі пробійні заклики, а не лише "стоп до входу"».
- HANDOFF, BACKLOG і `docs/changes/`: те саме одним реченням.

### 3. Середня: BACKLOG відкладає роботу до події, яка вже сталася
«Робити, коли в CSV з'явиться перший такий заклик», а пункт охоплює й трекер закликів. У `docs/calls/calls.csv` пробійні заклики вже є, і їхні примітки це кажуть:
- `QG-HYPE70-1116` («пробійна умова», ринок 66.63, рівень 70, стоп 60). У `docs/calls/REPORT.md` він «у позиції», вхід 69.76, −11.8 %, тобто саме випадок із зауваження 2.
- `QG-NQ27K-1117` («пробійна умова», рівень 27 300, стоп 26 290). У звіті «стоп ✗», −3.7 %. Чи виконалась умова автора, я не перевіряв.

Виправлення: у BACKLOG і `docs/changes/` написати, що в `docs/calls/calls.csv` такі рядки вже є (щонайменше ці два), а умову «коли з'явиться перший» залишити тільки для годинних CSV або замінити іншим тригером. Рядки CSV і правила не міняти: це зміна поведінки поза пунктом 564.

### 4. Низька: README, пояснення `stopped_before` суперечить застереженню
Речення «ціна пройшла зону й стоп раніше (…)» лишилося безумовним, а нижче того самого пункту сказано, що ціна до рівня могла не дійти. Замінити «за відкриттям не входимо: ціна пройшла зону й стоп раніше» на «за відкриттям не входимо: для заклику-лімітки це означає, що ціна пройшла зону й стоп раніше».

### 5. Низька: «будь-яка ціна входу — лімітка» неточно для `calls_hourly`
`scripts/calls_hourly.py` (рядки 216–230) входить за ринком, якщо `entry_type=mkt` або якщо тип порожній, `cancel_utc` немає і єдина ціна в межах 0.5 % від ринку. Docstring самого скрипта це каже, README і картка пункту 564 спрощують. У README написати «входу стоп-ордером немає: ціна входу — лімітка (у `calls_hourly`, крім ринкових входів)».

## Не стосується
Трекер `README` в іншому (вхід на краю зони, −1R, порядок стопу й цілі) відповідає `evaluate_call`. Текст `trader_eval` зауважень не має. Інваріанти й безпеку не зачеплено: мережі, коду ордерів і нових інструментів немає.

## Повторне рев'ю (05.12)

**Остаточний вердикт: approve.** Усі п'ять зауважень закрито.

1. Docstring `analytics/calls.py` виправлено: твердження про пройдені зону й стоп тепер лише для заклику-лімітки.
2. Випадок «стоп далі за ринок або без стопу» описано в `trade_replay`, `analytics/calls.py`, README, HANDOFF, BACKLOG і `docs/changes/`. Docstring `calls_hourly` каже загально «filled at the first open without its trigger», цього досить.
3. BACKLOG і `docs/changes/` називають наявні рядки. Перевірено за `docs/calls/calls.csv` і `REPORT.md`:
   - `QG-HYPE70-1116`: стопу немає. Розробник правий, а в зауваженні 3 вище була моя помилка: 60 — це `horizon_days`, не стоп. Вхід 69.76 нижче рівня 70.
   - `QG-NQ27K-1117`: рівень 27 300, стоп 26 290, вхід 27 300, ринок на момент посту 26 816. Вхід на краю означає, що 18.11 день відкрився не нижче рівня, тож формулювання «вхід правдоподібний» відповідає коду. Саму умову автора за свічками я не перевіряв.
4. Пояснення `stopped_before` у README обумовлено.
5. Виняток для ринкових входів у `calls_hourly` збігається з кодом (`plan` і рядки 215–230).

Поведінку не змінено: diff у `src/` і `scripts/` — лише docstring. `make lint` чистий. `tests/test_trade_replay.py`, `tests/test_trader_eval.py`, `tests/test_calls.py`: 69 passed. Повний набір не запускав.

Дрібне, не блокує: у `analytics/calls.py` після вставки речення «The call counts as a resting limit …» стоїть одразу за «check such rows by hand», хоча стосується випадку `stopped_before`. Це наслідок мого ж запропонованого тексту.
