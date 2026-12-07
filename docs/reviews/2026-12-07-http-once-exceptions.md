# Рев'ю C: `Http._once` мапить InvalidURL / CookieConflict / StreamError (пункт 582)

**Вердикт: request changes** (один блокер класу 1, правка в один рядок і один тест).

Що перевірено: незакомічений `git diff` (`src/tradedesk/core/http.py`, `docs/BACKLOG.md`, картка standing-improvements), нові `tests/test_http_exceptions.py` і `docs/changes/2026-12-07-http-once-exceptions.md`.

## Перевірено самостійно
- `make lint`: чисто. `uv run pytest -q tests/test_http_exceptions.py tests/test_http_auth.py tests/test_core.py`: 58 passed.
- Ієрархія в установленому httpx 0.28.1 (`__mro__`): `InvalidURL` і `CookieConflict` — прямі підкласи `Exception`; `StreamError` (і `StreamConsumed`, `StreamClosed`, `ResponseNotRead`, `RequestNotRead`) — `RuntimeError`; жоден не підклас `HTTPError`. `TimeoutException` ⊂ `HTTPError` ловиться першим, як і раніше. Нова гілка `config` стоїть перед `HTTPError`, тож порядок правильний і тоді, якщо майбутній httpx (у `pyproject` лише `httpx>=0.27`) зробить `InvalidURL` підкласом `HTTPError`.
- Тести падають на старому коді: прогнав `tests/test_http_exceptions.py` проти `git show origin/main:src/tradedesk/core/http.py` (модуль підмінено в `sys.modules`, скрипт у `~/.cache/tradedesk-agents/critic_http_once/oldcheck.py`): 10 failed, кожен сирим винятком httpx. Твердження файлу змін підтверджено.
- Очистка секретів: обидві гілки йдуть через `_fail` → `scrub` (`_unsecret`, потім `redact`). Проба зі справжнім `InvalidURL` від httpx (ключ у порту URL, `secrets=(key,)`): `detail` і `health.last_detail` = `InvalidURL: Invalid port: '***'`. Повідомлення httpx про керівні символи й довжину URL самого URL не містять.
- Облік health: нова гілка `config` викликає `_fail` один раз і одразу виходить; `StreamError` іде в `last` і `_fail` після циклу, як решта мережевих помилок. Тест перевіряє `failures == 1`. `config` є в `REASONS` і в `NO_RETRY_REASONS` (`is_permanent` → True), тож вищі шари не ретраять детерміновану помилку; `network` для `StreamError` лишається тимчасовою.
- Кеш: збої не кешуються (у `_Absent` іде лише `data_unavailable`), шлях не змінився. `_unsent_only`: `InvalidURL` виходить до відправки без повтору в обох режимах; `StreamError` не входить у `_UNSENT`, тож з `retry_unsent_only` маємо `break` (тест `test_stream_error_not_retried_when_unsent_only`). Інші гілки (`TimeoutException`, `HTTPError`, статуси) побайтно ті самі.
- Інваріанти 2 і 7: нового мережевого коду немає; лінивий `_client` і `aclose()` не змінено.
- Ослаблені тести: існуючі файли в `tests/` не змінено, прибраних чи послаблених перевірок нема.

## Класи з ретроспективи
1. **Екстремальний вхід на сусідніх шляхах:** пробою перевірив керівний символ у шляху (`InvalidURL` → `config`), URL > 65 536 символів (`config`), кирилицю в шляху (httpx кодує, ок), об'єкт у `params` (ок), зламаний `base_url` (httpx приймає), не-ASCII у значенні заголовка — **вилітає**, див. п. 1.
2. **Час і рестарти:** не стосується. Стану, таймерів і кількох записів нема; виняток синхронний, наполовину зробленого кроку не лишається.
3. **Старий стан і нова логіка:** збереженого стану нема. Нова причина `config` вже є в `REASONS`, її споживачі (`is_permanent`, health, `missing`) її знають.

## Зауваження

1. **БЛОКЕР (клас 1, інваріант 1): `UnicodeEncodeError` з не-ASCII значення заголовка проходить повз `_once`.** `httpx.AsyncClient` будується ліниво у властивості `_client`, а її читають усередині того самого `try` (рядок 157). Якщо ключ з оточення, який провайдер кладе в заголовок (`x-cg-demo-api-key`, `Authorization: Bearer …`), має не-ASCII символ (кирилична літера з розкладки, «лапки» з месенджера), `httpx.Headers` кидає `UnicodeEncodeError` (`_models.py:82`, `value.encode("ascii")`) на кожному виклику. Проба: `Http("t2", "https://e.test", headers={"api_key": "ключ123456"})` → `get_json` → `ESCAPED UnicodeEncodeError`. Ні `Builder.guard` (ловить лише `ProviderError`), ні `server.py` його не ловлять, тож інструмент падає. Помилка була й до правки, але живе в тому самому ланцюжку `except`, а саме цей ланцюжок пункт 582 закриває. Docstring тесту й файл змін обіцяють, що в `ProviderError` перетворюються всі винятки, а цей шлях лишився відкритим. **Правка:** додати `UnicodeEncodeError` до кортежу гілки `config` (`except (httpx.InvalidURL, httpx.CookieConflict, UnicodeEncodeError)`). Повідомлення `UnicodeEncodeError` значення не містить, лише кодек і позиції, але воно все одно йде через `_fail`. Тест: `Http(..., headers={"x-api-key": "ключ123456"}, transport=MockTransport(...))` → `ProviderError` з `reason == "config"`, обробник транспорту не викликано, `failures == 1`, ключа немає в `detail`. Широкий `ValueError` не брати: він сховав би баги парсингу.

2. **Не блокує, інформаційне: `CookieConflict` з `client.request` на практиці не виникає.** У httpx 0.28 його кидає лише `Cookies.get()`, а надсилання запиту його не викликає. Гілка нешкідлива (захист на майбутнє), тест її покриває через підміну. Коментар «Raised while building the request» для `CookieConflict` неточний; за бажання уточнити його в тому ж раунді.

3. **Не блокує: `InvalidURL` з вводу користувача рахується як збій провайдера з причиною `config`.** Керівний символ або надто довгий рядок у символі інструмента дасть `config` і після одного виклику переведе провайдера в health у `down` (проба: `status: down`, `failures: 1`). Те саме вже робить 404 на невідомий символ без `expect_404`, тож поведінка узгоджена з наявною, і до правки такий виклик узагалі валив інструмент. Окремої дії не треба.

## Що зробити
П. 1: один рядок у `http.py` і один тест у `tests/test_http_exceptions.py`. Після цього — approve без нового повного рев'ю, достатньо перевірити цей тест і `make lint`.

## Повторне рев'ю

**Вердикт: approve.**

Перевірено самостійно:
1. **П. 1 закрито.** `http.py:162`: `except (httpx.InvalidURL, httpx.CookieConflict, UnicodeEncodeError)` → `raise self._fail("config", …)`, без ретраю (вихід з циклу на першій спробі). Широкого `ValueError` немає. Гілка стоїть після `TimeoutException` і перед `(httpx.HTTPError, httpx.StreamError)`, тож решта шляхів не змінилась. Проба (`critic_http_once/oldcheck.py new`): не-ASCII заголовок → `ProviderError config "UnicodeEncodeError: 'ascii' codec can't encode characters in position 0-3: …"`, значення ключа в `detail` немає. Лінивий клієнт після збою не зберігається, тож кожен наступний виклик так само дає `config`, а не сирий виняток.
2. **Новий тест падає без правки.** `test_non_ascii_header_value_is_config_error` перевіряє `reason == "config"`, `calls == 0`, `failures == 1` і відсутність ключа в `detail` та `last_detail`. Прогін файлу проти `origin/main:src/tradedesk/core/http.py`: 11 failed, цей тест падає з сирим `UnicodeEncodeError` у `httpx/_models.py:82`.
3. **Коментар про `CookieConflict` точний:** «defensive: httpx 0.28 raises it only from Cookies.get(), never while sending», як я й зазначав у п. 2. Docstring тестового файлу каже те саме.
4. `make lint`: чисто. `uv run pytest -q tests/test_http_exceptions.py`: 11 passed.
5. Ослаблених перевірок немає: наявні файли в `tests/` не змінено, новий файл лише додає перевірки.

Не блокує: у `docs/changes/2026-12-07-http-once-exceptions.md`, рядок 2, досі написано, що `InvalidURL` і `CookieConflict` «обидва виникають під час збирання запиту». Рядок 3 того ж файлу це уточнює, тож за бажання виправити формулювання під час злиття.
