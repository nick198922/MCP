# Рев'ю: `Http.get_bytes(expect_404=...)` для `liquidation_map` (пункт 609), 12.12

Режим C (код, `core/`). Предмет: незакомічений diff у `src/tradedesk/core/http.py`, `src/tradedesk/providers/binance_vision.py`, `src/tradedesk/tools/liq_map.py`, `tests/test_liq_map_tool.py`, нові `tests/test_http_get_bytes_expect_404.py` і `docs/changes/2026-12-12-get-bytes-expect-404.md`, рядки в `docs/BACKLOG.md`, `docs/HANDOFF.md`, картці `IDEA-20261102-standing-improvements` (п. 609).

## Вердикт: approve

Блокерів немає.

## Що перевірено самостійно

- `make lint`: чисто (ruff check, format --check).
- `uv run pytest -q tests/test_http_get_bytes_expect_404.py tests/test_liq_map_tool.py tests/test_oi_flush.py`: 33 passed (`test_oi_flush` додано, бо там прямі тести `um_metrics_daily`).
- Мутаційна проба (скрипт поза клоном, код під рев'ю не змінювався): monkeypatch, що (а) `um_metrics_daily` не передає `expect_404` у `get_bytes`, (б) `get_bytes` не передає `expect_404` у `_once`. Під обома мутантами падають `test_archive_404_days_are_missing_but_not_health_failures`, а під (б) ще й `test_404_with_expect_404_is_unavailable_not_retried_and_not_a_failure` і `test_expected_404_keeps_a_real_failure_streak`. На незміненому коді тест інструмента проходить. Отже тести справді ловлять регресію, а не лише фіксують поточний стан.
- Ослаблені тести: diff у `tests/` лише додає рядки. Жодного `assert`, `pytest.raises` чи `approx` не видалено й не послаблено.

## Інваріанти CLAUDE.md

1. **Інструмент не кидає назовні:** `_metrics_day` і далі ловить `ProviderError` і повертає його. 404 з прапорцем, як і раніше, кидає `ProviderError(data_unavailable)` (`http.py:484`), тож шлях `missing` у `liquidation_map` не змінився. Тест інструмента перевіряє `missing.metrics` (reason, detail з переліком днів) і попередження «4 of 5 archive days are missing».
2. **Мережа лише через `Http`:** нових мережевих викликів немає, параметр просто проходить у вже наявний `_once(..., expect_404=)`.
3. **Семантика health:** гілка 404 з `expect_404` у `_once` (рядки 479–485) уже існувала для `request_json` (ForexFactory, пункт 520), тож у `get_bytes` нової логіки health немає. `answered` збільшує лише `calls`, не чіпає `failures`, `consecutive_failures`, `last_ok_at`, `last_reason`. Тест `test_expected_404_keeps_a_real_failure_streak` перевіряє, що 404 після 503 серію збоїв не обриває. Після 404 `get_bytes` до `self._health.ok` не доходить, бо `_once` кидає виняток, тож успіх не зараховується (перевірено `last_ok_at is None`). Ретраю немає: 404 кидається до гілки `_RETRY_STATUS`, і тести рахують 1 запит на виклик. 5xx (3 спроби), 403 (1 спроба) і мережеві помилки з прапорцем і далі йдуть через `_fail` і рахуються збоями (параметризований тест: 503, 500, 403; другий блок тесту інструмента: 503 дає `failures == 2`).
4. **Поведінка за замовчуванням:** `expect_404: bool = False` keyword-only і в `get_bytes`, і в `um_metrics_daily`. Grep: усі 9 скриптів `verify_*`, що викликають `um_metrics_daily`, і `tests/test_oi_flush.py` викликають його без прапорця, а всі інші методи `BinanceVision` викликають `get_bytes` без нього. Їхня поведінка (404 як збій) не змінилась, це фіксує `test_404_without_expect_404_is_still_a_failure`.
5. Чеклист нового інструмента не застосовується (інструмента не додано). Запис у `docs/changes/` є, рядок BACKLOG (п. 5 рев'ю 2026-12-11) закрито, HANDOFF доповнено винятком.

## Три класи (зачеплено кеш/health-стан)

1. **Крайній або зіпсований ввід на сусідніх шляхах:** тіло 404 бінарне або не XML. `snippet` береться через `resp.text[:160]` з `scrub`, так само як у гілці без прапорця (код не змінено). Символ і день і далі проходять `_check` і `_check_day` до запиту (`test_oi_flush` відхиляє `../x` і `2025/10/10`). Нового розбору немає.
2. **Час і рестарти:** `get_bytes` не кешує ні успіх, ні 404 (тест рахує 3 запити на 3 виклики). Тому вчорашній файл, який ще не вийшов, підтягнеться наступним викликом після публікації, без «застряглого» `_Absent`. У `liquidation_map` власного кешу немає (grep `cache|ttl` порожній). Лічильники health живуть лише в пам'яті, а `asyncio.gather` за днями збільшує їх синхронно, без `await` між читанням і записом, тож гонки немає.
3. **Старий стан і нова логіка:** нових збережених станів, форматів кешу чи статусів немає. `answered` уже існував, і `system_health` та алерт (3 збої поспіль) читають ті самі поля.

## Зауваження (не блокують, змін не вимагають)

1. **Повний злам шляху архіву не видно в health.** Якщо Binance Vision змінить структуру URL метрик, кожен день дасть 404, і `binance_vision` у `system_health` лишиться `ok`. Це свідомий компроміс, той самий, що й для ForexFactory (пункт 520). Користувача він не вводить в оману: інструмент поверне `ok=false` і `missing.metrics` з `HTTP 404` у detail, тож збій видно у відповіді. Окремий пункт заводити не треба. Якщо колись знадобиться, сигнал «0 із N днів» можна винести в алерт.
2. Текст у картці (п. 609) згадує «як у `Http.get` / `get_json`», а метод у `Http` називається `request_json` / `get_json` (`Http.get` немає). Це формулювання самої картки до роботи, на код не впливає.
