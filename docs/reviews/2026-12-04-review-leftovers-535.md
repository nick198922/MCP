# Рев'ю C: залишки рев'ю 04.12 (пункт 535)

Дата: 2026-12-04. Об'єкт: незакомічені зміни в клоні агентів (`providers/liquidations.py`, `scripts/check_collection_coverage.py`, `analytics/portfolio.py` (лише докстринг), `docs/BACKLOG.md`, постійна картка, два файли тестів, `docs/changes/2026-12-04-review-leftovers-535.md`).

## Вердикт: request changes

Одна дрібна регресія у виводі скрипта повноти збору. Виправлення займає один символ. Решта зроблена коректно.

## Знахідки

1. **[Середня, блокує] `scripts/check_collection_coverage.py`, рядок 373: з рядка журналу зник пробіл.** Раніше f-рядок закінчувався на `{v['connected_share']:.2%} "`, тепер на `{_pct(v['connected_share'], 2)}"`, а наступний рядок починається з `f"short hours`. Я сам запустив `_print` на порожній БД (міграція 41, `--now` = старт + 30 хв і + 3 год). Вивід: `connected n/ashort hours (< 3300s) 0 …` і `connected 0.00%short hours (< 3300s) 2 …`. Ламається саме той рядок, на якому стоїть звіт `docs/verification/2026-12-04-collection-coverage-midperiod.md`, причому і для звичайної частки, а не лише для `n/a`. Тест цього не ловить, бо `"connected n/a" in out` проходить і зі злитим текстом. **Що виправити:** повернути пробіл (`…, 2)} "`; з лімітом рядка 140 це вміщається), а в тесті перевіряти `"connected n/a short hours" in out`. Ще бажано перевіряти звичайну частку журналу (напр. `"connected 0.00% short hours"` при `now` = старт + 3 год).

2. **[Перевірено, ок] Парсери ліквідацій.** Браковане відсікається: `isinstance(ts_raw, bool)` у Binance (зокрема запасне `E`), Bybit і OKX, а також `not symbol` / `not inst_id`. Нових шляхів для винятків немає: `isinstance` і перевірка на порожність не кидають, а `ts_raw = …` стоїть усередині наявного `try`. Коректні повідомлення розбираються як раніше. `T = false` у Binance, як і до зміни, переходить на `E` (`ts == 1_568_014_460` у тесті). Bybit і OKX відкидають лише зіпсований елемент, а сусідній валідний лишається (`== [good_bybit]`, `== [good_okx]`). На старому коді тест падає: `T = true` давав рядок, а не `None`. Числовий `ts = 1` (1970) і далі проходить, бо нижньої межі немає. Рев'ю `liq-parsers-bounds` допускало будь-який із двох варіантів, тож це інформаційне зауваження, не дефект.

3. **[Перевірено, ок] `None`-частки в `_print`.** `share` (рядок 114), `connected_share` (154) і `ok_share` (203) справді бувають `None`, і всі три тепер ідуть через `_pct`. На старому коді тест падає з `TypeError`. Звичайна частка друкується так само (`0/30 (0.0000%)`), окрім знахідки 1.

4. **[Перевірено, ок] Докстринг `underlying_of` відповідає коду.** `ETHBTC_261226` повністю збігається з `_DATED_SUFFIX`, але `ETHBTC` не закінчується на USDT/USDC, тому `_joined_usd_pair` дає `None`, а `re.split` дає `ETHBTC`. `ETH_BTC` не збігається (немає 6 цифр), тому виходить `ETH`. Нова редакція точніша за стару («not this shape»).

5. **[Перевірено, ок] Рядок сита в BACKLOG відповідає картці `IDEA-20261024-strategy-sieve`.** Крок 4 там `[x]` із тими самими двома картками. Кроки 3б і 5 там `[ ]`, і їхній текст передано близько до оригіналу (критерій «вбити» для 3б, «демо як тестова версія … квант → критик B» для 5). Батьківський пункт лишається `[ ]`.

6. **[Перевірено, ок] Пункт про опис `liquidations_history`.** Assert `"measured on BTC and ETH only" in liq` уже є (`tests/test_coinalyze_exchanges.py:218`), тож «нічого не змінено» правда.

7. **[Перевірено, ок] Інваріанти CLAUDE.md.** Парсери лишаються чистими, I/O і мережу не зачеплено, нових інструментів, коду ордерів і ключів немає. Скоуп відповідає пункту 535. Файл змін на місці, рядок 535 у картці теж.

## Що перевірено самостійно

- `git diff` усіх змінених файлів і файл змін, який ще не в git.
- `make lint`: `All checks passed!`, формат чистий.
- `uv run pytest -q tests/test_liquidations.py tests/test_collection_coverage.py tests/test_positions.py`: 155 passed.
- Вивід `_print` на порожній БД у двох точках часу (знахідка 1).
- Код `underlying_of` / `_joined_usd_pair`, `[x]`/`[ ]` у картці сита, assert у `tests/test_coinalyze_exchanges.py`.

## Виправлення

Знахідку 1 виправлено (повторного рев'ю ще не було).

- `scripts/check_collection_coverage.py`: повернуто пробіл у кінці f-рядка журналу, перед `short hours`.
- `tests/test_collection_coverage.py`: перевірка тепер `"connected n/a short hours"`; додано другий вивід при `now` = старт + 3 год з перевіркою `"connected 0.00% short hours"`.
- `make lint` чистий; `uv run pytest -q tests/test_collection_coverage.py`: 10 passed.

## Повторне рев'ю (04.12)

### Вердикт: approve

Перевірено самостійно:

1. `git diff scripts/check_collection_coverage.py tests/test_collection_coverage.py`: у f-рядку журналу знову є пробіл у кінці, `connected {_pct(v['connected_share'], 2)} "`. Далі в тому ж рядку йде `short hours`, тож склейки `n/ashort` / `0.00%short` більше немає. Інші два виклики `_pct` (`share`, `ok_share`) без змін, і пробіли довкола них правильні.
2. Тест перевіряє обидві гілки `_pct` у цьому місці: `"connected n/a short hours"` (немає жодної повної години) і `"connected 0.00% short hours"` (старт + 3 год, дві повні години без підключення). Без пробілу обидва assert-и впали б, тобто тест ловить саме цей дефект.
3. `uv run pytest -q tests/test_collection_coverage.py`: 10 passed.
4. `make lint`: `All checks passed!`, формат чистий.

Знахідку 1 закрито. Інших змін у цих двох файлах, крім заявлених, немає.
