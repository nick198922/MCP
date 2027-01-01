# Рев'ю (режим C): savage_daily_recon, часткові бари після ProviderError (п. 670)

Вердикт: **request changes**

Перевірено сам: diff, `make lint` (чисто), `uv run pytest -q tests/test_savage_daily_recon.py` (35 passed), проба `new_events` (нижче), читання `fetch_bars`, `fetch_market`, `new_events`, `market_state`, `main`.

## Знахідки

1. **BLOCKING. NEW_EVENTS не лишається `yes` при обрізаних даних.** `main` скидає `market.error = None` і ставить `truncated`, а `new_events()` (рядки 243-246) дивиться лише на `error` і порожній `body`. Проба: `new_events({'market': {'error': None, 'truncated': 'x', 'body': {'n': 3}, 'zone_touch_ms': None}})` повертає `(False, [])`, тобто `NEW_EVENTS: no`. До зміни цей випадок давав `yes (market data missing)`. Тепер обрізаний запит, де дотик зони міг бути в відсутніх барах, дає «нічого нового», хоча дані неповні (це хибне «no» — клас, який рев'ю має ловити). Виправлення: у `new_events` додати гілку `if mkt.get("truncated"): reasons.append("market data truncated")` (незалежно від `zone_touch_ms`; якщо зона вже торкнулась у наявній частині, додати обидві причини).

2. **BLOCKING (тест). `test_main_marks_truncation_and_keeps_new_events_yes` не перевіряє вимогу.** Він проходить лише тому, що в tmp-стані відсутні файли й інші причини дають `yes` (`*.csv unreadable`); це не залежить від обрізання. Тому знахідка 1 тестом не виявлена. Додати тест на чистому `new_events` (усі секції без причин, `truncated` задано, `body` непорожній) з очікуванням `True` і причини про обрізання; та `main`-тест, де інші джерела дають «no».

3. Не блокує. Якщо у `bars` лише `prev`-бар (`body` порожній), помилка лишається `market ERROR`, як раніше. Поведінка коректна, тесту на цей випадок нема (бажано один рядок).

## Що в порядку

- Збій на сторінці 1: `fetch_market` повертає `([], err)`, `market ERROR` і `market data missing`: покрито `test_fetch_market_failure_on_page_1_returns_no_bars` і `test_main_page_1_failure_is_still_market_missing`.
- Часткові бари: `into` наповнюється посторінково, `bars += got` мутує той самий список; `test_fetch_market_keeps_bars_fetched_before_a_page_2_failure` перевіряє бари й `aclose`.
- Позначення в звіті (`market TRUNCATED ...`) і в JSON (`market.truncated`) є та тестується.
- Інваріанти CLAUDE.md: виняток назовні не йде (обидва `except` повертають `got`), мережа лише через `rt.exchanges.public_get`, нового I/O нема.
- Класи: (1) некоректний вхід: порожня сторінка завершує цикл, `parse_klines` не змінювався; (2) час/рестарти: `finally` з `aclose` не змінено, повторної роботи нема; (3) старий стан: JSON без `truncated` читається через `.get`, нових обов'язкових полів нема.
- Послаблених тверджень у `tests/` немає (diff лише додає).
