# Рев'ю: `core/http.py`, неправильний базовий URL → `config` (10.12)

Режим C. Предмет: незакомічений diff у клоні — `src/tradedesk/core/http.py` (гілка `config` у `Http._once`: `UnicodeEncodeError` → `UnicodeError`), `tests/test_http_exceptions.py` (+2 тести), `docs/BACKLOG.md` (рядок 331), `docs/changes/2026-12-10-http-bad-base-url.md`. Джерело задачі: [рев'ю 2026-12-10-connect-time-address-check](2026-12-10-connect-time-address-check.md), п. 5.

**Вердикт: request changes.** Блокер один (п. 1): розширена гілка `config` ловить і `IDNAError`, причиною якого є відповідь постачальника, а не наша конфігурація. Коментар у diff стверджує, що такого не буває. Сама правка для базового URL правильна: сирий `IDNAError` більше не виходить назовні.

## Що перевірено самостійно

- `make lint`: чисто. `uv run pytest -q tests/test_http_exceptions.py tests/test_http_headers_redirects.py`: 103 passed.
- `_once` прочитано повністю (рядки 410–479). У `try` лише `await self._client.request(...)`. `resp.json()` стоїть у гілці `else` з власним `except (ValueError, JSONDecodeError)` (`UnicodeDecodeError` — це `ValueError`, тож поведінка та сама: `backend_error`). `resp.text` декодує з `errors="replace"`. Жоден виняток, який раніше обробляла інша гілка (`InvalidURL`, `_RedirectRefused`, `TooManyRedirects`, `HTTPError`/`StreamError`, `TimeoutException`), не є підкласом `UnicodeError`. Отже, розширення не забирає в іншої гілки нічого з того, що вона обробляла раніше. Нові в `config` лише винятки, які раніше вилітали сирими.
- Проба `~/.cache/tradedesk-agents/critic_probe_resp.py` (MockTransport, обидва режими `follow_redirects`): байти не з UTF-8 у заголовку, у `Set-Cookie`, вигаданий `charset=xn--`, тіло не з UTF-8, тіло UTF-16, 500 з поганим тілом або charset. Жоден випадок не дійшов до `config` і не вилетів сирим: 200 → OK, тіло не з UTF-8 → `backend_error` «non-JSON», 500 → `backend_error` з повтором, як і раніше.
- Проба `~/.cache/tradedesk-agents/critic_probe_idna.py` (базові URL `xn--.com`, `xn--zz.com`, `xn--<secret>.com`, мітка з 64 символів, `a..com`, довга мітка з не-ASCII, `xn--a.example/v1/<secret>`; з MockTransport і з реальним бекендом, з редиректами й без). `xn--…` дає `config` з `IDNAError` / `InvalidCodepoint` (підклас `IDNAError`) за 0 запитів. Довга мітка й порожня мітка: без редиректів `network` (ConnectError від резолвера), з редиректами `_GuardedBackend` перетворює `UnicodeError` резолвера на `ConnectError` → `network`. Не-ASCII мітка → `InvalidURL` → `config`, як і до правки.
- Пункт (2) задачі: `_RedirectRefused` (і його підклас `_AddressRefused`) успадковує `Exception`, а не `UnicodeError`. Гілка `config` стоїть вище, але його не ловить. Location `https://xn--/x` для клієнта з `follow_redirects=True` дає `backend_error` за 1 запит («malformed redirect Location refused (IDNAError …)»): перевірено пробою, а також наявним тестом у `test_http_headers_redirects.py`.
- Пункт (3), секрети: деталь проходить через `_fail` → `scrub` (точні рядки секретів, потім `redact` пар key=value і обрізання до 200). Повідомлення `IDNAError` загальні («Invalid A-label», «Malformed A-label …»). `InvalidCodepoint` показує розкодовану мітку, а не сирий текст. У пробі з секретом у мітці й у шляху секрет не з'явився в деталі. Інваріант 2: нового мережевого коду немає. Інваріант 1: для базового URL виконано, виняток назовні не виходить.
- Ослаблені тести: `git diff -- tests/` не видаляє й не послаблює жодного `assert` / `pytest.raises` / `approx`; змінено лише рядок імпорту.

## Знахідки

1. **БЛОКЕР (клас 1, некоректний вхід на сусідньому шляху): відповідь постачальника позначається як `config`.** У клієнта без `follow_redirects` (а це більшість провайдерів) хука немає. Проте httpx і з `follow_redirects=False` будує `response.next_request` через `_build_redirect_request` → `_redirect_url`. Там `URL(location)` обгорнуто (`InvalidURL` → `RemoteProtocolError` → `network`), а `url.host` у `copy_with(host=…)` / нормалізації — ні: Location з поганою A-міткою кидає `IDNAError` уже **після** відповіді сервера. Проба `~/.cache/tradedesk-agents/critic_probe_loc.py` на новому коді:
   - `302 Location: https://xn--/x` → `ProviderError config: IDNAError …`, requests=1, `health.last_reason=config`;
   - для порівняння, `https://0177.0.0.1/x` і повноширинні цифри → `network` (RemoteProtocolError), а `https:\\127.0.0.1/x` → `config` (`InvalidURL`; цей випадок давній, до правки).

   До правки `IDNAError` вилітав сирим (гірше), тепер у health з'являється «збій нашої конфігурації», хоча поламано відповідь постачальника. Саме такий дефект пункт 598 виправляв для клієнтів з редиректами. Новий коментар у `_once` («A bad A-label in a redirect Location never gets here: the redirect hook reads it inside its own try») хибний для клієнтів без `follow_redirects`, і запис у `docs/changes/` повторює те саме твердження.
   **Виправлення:** для клієнта без `follow_redirects` поставити легкий response-хук: перша частина `_refuse_unsafe_redirect` (`httpx.URL(location)`, `location.host`, `resp.request.url.join(location)`, `url.host` у `try`; на `InvalidURL` / `UnicodeError` або схему без хоста — `_RedirectRefused`) без резолву й без перевірок https/IP. Наприклад, винести її в `_check_location(resp)`, викликати з обох хуків і ставити `event_hooks={"response": [_check_location]}`, коли `follow_redirects=False`. Тоді 3xx з поламаним Location дає `backend_error` за 1 запит, як у клієнта з редиректами. Заодно це закриває давній випадок з бекслешем (`InvalidURL` → `config`) для таких клієнтів. Тест: `Http` без редиректів, `302` з `https://xn--/x`, `https://xn--zz.example.com/x` і `https:\\127.0.0.1/x` → `reason == "backend_error"`, `calls["n"] == 1`, `last_reason == "backend_error"`. Виправити коментар у `_once` і запис у `docs/changes/`.

2. **Незначне: `test_redirect_refusal_stays_backend_error` нічого не перевіряє в цьому diff.** Тест кидає `_RedirectRefused` прямо з обробника транспорту. Цей клас не є `UnicodeError`, тож тест проходить і на старому, і на новому коді й не впаде за жодного варіанта цієї правки. Реальну взаємодію (хук → `_RedirectRefused` → `backend_error` для `xn--` у Location) уже покриває `test_http_headers_redirects.py`. Тест можна лишити як захист від того, що `_RedirectRefused` колись успадкує `ValueError`, але в докстрінгу варто прямо так і написати. Або замінити його на тест із п. 1.

3. **Незначне, документація.** Запис у BACKLOG (рядок 331) посилається на `docs/changes/…` звичайним текстом, без лінка, на відміну від сусідніх пунктів. Після виправлення п. 1 треба доповнити і BACKLOG, і `docs/changes/` реченням про клієнти без редиректів.

## Класи з ретроспективи

1. **Некоректний вхід на сусідніх шляхах:** перевірено пробами (база з `xn--`, довгі й порожні мітки, не-ASCII, секрет у мітці; заголовки, cookie, charset і тіло з битими байтами; Location з `xn--`, `0177…`, повноширинними цифрами, бекслешем) для клієнтів з редиректами й без. Знайдено п. 1.
2. **Час і перезапуски:** стану немає. Гілка `config` спрацьовує до відправлення або одразу після першої відповіді, без повтору й без запису в кеш (`_once` кидає, `fetch` не повертає `_Absent` для `config`). Токен лімітера береться один раз. Лінивий `_client` після `aclose()` перестворюється, як і раніше (рядки 379–387 прочитано).
3. **Старий стан і нова логіка:** нових збережених форматів немає. `config` — наявне значення reason у health, тож споживачі `system_health` його вже знають.

## Перелік блокерів

- П. 1: `IDNAError` з Location у 3xx-відповіді клієнту без `follow_redirects` позначається як `config` (а коментар каже, що так не буває). Потрібні хук розбору Location для таких клієнтів, тест і виправлений коментар.

---

# Повторне рев'ю (10.12)

**Вердикт: approve.** Блокер п. 1 закрито. Поведінка клієнтів з `follow_redirects=True` не змінилась. Звичайні 3xx клієнт без редиректів і далі повертає викликачеві. Секрети не витікають.

Предмет: `_parse_location` (винесено з `_refuse_unsafe_redirect`), хук `_check_location` для `Http(follow_redirects=False)`, коментар у `_once`, 3 нові тести в `tests/test_http_exceptions.py`, `docs/changes/2026-12-10-http-bad-base-url.md`, рядок 331 у BACKLOG.

## Що перевірено самостійно

- `make lint`: чисто. `uv run pytest -q tests/test_http_*.py tests/test_core.py`: 178 passed.
- **Блокер.** Проба `~/.cache/tradedesk-agents/critic_probe_loc.py` на новому коді: `https://xn--/x`, `https:\\127.0.0.1/x`, `https://0177.0.0.1/x` і повноширинні цифри дають `backend_error` «malformed redirect Location refused …», requests=1, `health.last_reason=backend_error`. До правки було `config` / `config` / `network` з повтором / `network` з повтором.
- **Порівняння зі старим кодом.** Проба `~/.cache/tradedesk-agents/critic_probe_loc2.py` завантажує `origin/main:src/tradedesk/core/http.py` поруч із новим модулем і проганяє 22 варіанти 3xx в обох режимах.
  - `follow_redirects=True`: усі 22 результати збігаються зі старим кодом дослівно, включно з кількістю запитів.
  - `follow_redirects=False`: без змін лишились абсолютний і відносний Location (`/path?a=1`, `rel`, `?q=2`), `//other.example.com/z`, порожній Location, Location з пробілами, кирилиця і байти не з UTF-8 у шляху, `http://127.0.0.1/x`, `https://host:99999/x`, а також 300, 304 і 302 без Location і 399. У всіх цих випадках 3xx повертається викликачеві, n=1.
  - Змінились лише зламані Location: `xn--` (раніше сирий `IDNAError`), `mailto:x@y` (раніше `config`), `0177…` і `URL too long` (раніше `network` з повтором, n=2), а також `https:///x` (див. п. R1). Тепер усі вони дають `backend_error` з n=1.
- **Секрети.** Проба `~/.cache/tradedesk-agents/critic_probe_loc3.py`: секрет у порту, у хості IPv4, в A-мітці, у query і в IPv6-літералі Location. У деталі він з'являється як `***` або не з'являється взагалі. У `ProviderError` і в `health.last_detail` секрету немає: `_RedirectRefused` іде через `_fail` → `scrub`.
- **Тести.** `git diff -- tests/` лише додає тести, жодного `assert` / `pytest.raises` / `approx` не прибрано. Параметризований тест на 4 Location впав би на старому коді: перевірено вище, там було `config`, сирий виняток і `network`. `test_parseable_location_without_follow_redirects_is_returned` захищає від того, щоб у хук клієнта без редиректів потрапила політика https/IP. Тест з п. 2 першого рев'ю прибрано, як і пропонувалось.
- **Код.** Прочитано: `_parse_location`, `_check_location`, `_refuse_unsafe_redirect` (новий виклик `_parse_location` стоїть до `_short_ipv4` / `_is_ip_literal`, як і раніше), `_client_args` і `_client` (рядки 362–406), `_once` (429–499). Інших записувачів `event_hooks` у `src/`, `scripts/` і `tests/` немає. `tests/test_verify_pm_sports_redirects.py` і далі забороняє скриптам писати `_client_args["event_hooks"]`. httpx копіює списки хуків у кожен новий клієнт, тож перестворення після `aclose()` хук не губить. Коментар у `_once` тепер правильний для обох видів клієнтів.

## Знахідки

R1. **Незначне, документація.** Для клієнта без редиректів `https:///x` (схема без хоста, але httpx його приймає й підставляє хост запиту) раніше повертався викликачеві як успішна 3xx-відповідь, а тепер дає `backend_error`. `mailto:x@y` раніше давав `config`. Обидві зміни правильні: така відповідь постачальника зламана, а 3xx-тіло, повернуте як успіх, — саме той дефект, через який `verify_pm_sports_step0.py` вмикає редиректи. Але речення в `docs/changes/` «Розбірний `Location` … клієнт без редиректів і далі повертає викликачеві як є» читається так, ніби `https:///x` теж повертається. Виправлення: додати в `docs/changes/` до переліку змін «`https:///x`, `mailto:` → `backend_error`». Злиття це не блокує.

## Класи з ретроспективи

1. **Некоректний вхід на сусідніх шляхах:** 22 варіанти Location і статусу, обидва режими, порівняння зі старим кодом (проба 2), секрети в п'яти частинах URL (проба 3). Сирих винятків немає, `config` від відповіді постачальника немає.
2. **Час і перезапуски:** хук без стану. Відмова не повторюється й не кешується (`_once` кидає до `fetch`-кешу). Лінивий клієнт після `aclose()` отримує той самий хук з `_client_args` (рядки 398–406).
3. **Старий стан і нова логіка:** збережених форматів немає. `backend_error` — наявний reason у health.

Блокерів немає.
