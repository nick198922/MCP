# Рев'ю C: пункт 598 — дефекти редиректів після 597 (неправильний `Location`, `binance_import` через `Http`)

**Вердикт: request changes.** Два блокери в класі «неправильний вхід на сусідніх шляхах»: виправлення закриває три `Location` з картки, але два інші неправильні `Location` усе ще обходять його. Перший дає виняток, який вилітає з `Http` назовні (інваріант 1). Другий дає ту саму мітку `config`, яку пункт мав прибрати. Частина `binance_import` зроблена добре.

Об'єкт: незакомічена зміна в клоні агентів (`src/tradedesk/core/http.py`, `scripts/binance_import.py`, `tests/test_http_headers_redirects.py`, `tests/test_binance_import_download.py`, `tests/test_network_boundary.py`, `docs/changes/2026-12-09-redirect-defects-598.md`, `docs/BACKLOG.md`, картка).

## Знахідки

1. **БЛОКЕР: `Location` з поганою A-міткою (`https://xn--/x`) кидає `idna.IDNAError` назовні з `Http`.** У `_refuse_unsafe_redirect` під `try` стоїть лише `url.join(...)`. Рядок 118 `host = (url.host or "")…` лежить поза `try`, а властивість `httpx.URL.host` декодує punycode (`idna.decode`) і для `xn--` кидає `IDNAError` (підклас `UnicodeError`). У `Http._once` цей виняток не ловить жодна гілка: там є лише `UnicodeEncodeError`, `_RedirectRefused` і `HTTPError`. Тому він виходить із `get_bytes` / `get_json` не як `ProviderError`. `Builder.guard` (`core/envelope.py:76`) ловить тільки `ProviderError`, отже інструмент на `cryptohftdata` (`runtime.py:319`, `follow_redirects=True`) кинув би виняток назовні. `binance_import fetch` падає з traceback, а `_save` не виконується. Перевірив зондом (зонд 1, рядок `b'https://xn--/x' … RAISED IDNAError: Malformed A-label`; трасування в зонді 2 вказує на `httpx/_urls.py:191 host`). Що зробити: перенести обчислення `host` у той самий `try` (наявний `except (httpx.InvalidURL, UnicodeError)` уже покриває `IDNAError`) і додати `"https://xn--/x"` у параметри `test_malformed_redirect_location_is_backend_error`. Зараз гілку `UnicodeError` не покриває жоден тест: усі три наявні випадки дають `InvalidURL`, що визнає й файл змін.

2. **БЛОКЕР: `Location` `https:\\127.0.0.1/x` усе ще йде в гілку `config`.** Хук бачить порожній host (схема є, `//` нема), тож відмови нема: `""` не loopback, схема https. Потім `httpx` у `_build_redirect_request` → `_redirect_url` робить `url.copy_with(host=request.url.host)` поза своїм `try`, і звідти летить `httpx.InvalidURL: For absolute URLs, path must be empty or begin with '/'`. `_once` записує це як `config: InvalidURL…`, а health знову показує збій нашої конфігурації. Саме цей дефект і мав закрити пункт: картка й BACKLOG прямо називали «обгортку `_build_redirect_request`». Перевірив зондом (зонд 1: `hits=1 … -> config: InvalidURL`; зонд 2: «hook passed», далі `copy_with` → `validate_path`). Що зробити: у хуку після розбору відмовляти, якщо `host` порожній (`_RedirectRefused("redirect without a host refused")`). Відносні `Location` (`/path`) після `join` мають host, тож ця умова зачіпає лише форми «схема без хоста» (`https:\\…`, `https:///x`), а справжнє сховище так не відповідає. Додати `"https:\\\\127.0.0.1/x"` у параметризований тест з тими самими перевірками: `backend_error`, `hits == [...download]`, `failures == 1`.

3. Не блокує. У рядку 1 `docs/changes/2026-12-09-redirect-defects-598.md` сказано, що повноширинні цифри «дають `InvalidURL`». Для цих конкретних байтів це правда, але `UnicodeError` у мережі все ж буває (п. 1). Після виправлення п. 1 варто додати фразу про `xn--`.

4. Не блокує (клас 3, старий стан). Старий код записував тіло помилки (наприклад, XML 403 від сховища) як `trades_*.csv` і ставив `file` у `downloads.json`, а новий `fetch` такі записи не переглядає («have …»). На мою думку, на сервері цього не сталося, і ось чому. Історію Binance уже імпортовано (`docs/knowledge/trading-strategy.md:104`), а XML-тіло в `read_files` → `trips_from_fills` впало б з `KeyError: 'Symbol'`, тобто імпорт не пройшов би. Сам каталог `/var/lib/tradedesk-mcp/journal/binance` для мене закритий (EACCES), тож прямо не перевірив. Можна дешево підстрахуватися: на `have file` перевіряти, що файл — zip або CSV із заголовком `Symbol`, інакше прибирати `file` і завантажувати знову.

## Що перевірено самостійно

- **Інваріант 2:** у `binance_import.py` прямий `httpx` прибрано, `download()` іде через `Http("binance_download", "", …, follow_redirects=True)`. Із `ALLOWED_SCRIPTS` прибрано `httpx`, тобто перевірку посилено, а не ослаблено. `tests/test_network_boundary.py` проходить.
- **Секрети:** `get_bytes` пише в evidence `tool="binance_trade_download"`, `args={}` (`core/http.py:331–337`), тож підписаного URL там нема. Деталь `InvalidURL` містить лише host або символ і позицію (у зонді видно повні тексти), далі `scrub`/`redact`. Скрипт друкує `e.reason: e.detail` і не друкує URL.
- **Захист з пункту 597 не ослаблено.** Диф `core/http.py` лише обгортає `join` у `try` (рядки 114–117), решту хука, `MAX_REDIRECTS` і гілки `_once` не змінено. `tests/test_spot_book_fold_script.py` і `tests/test_verify_pm_sports_redirects.py` проходять. Зонд підтверджує відмови для `http://[::ffff:127.0.0.1]`, `https://user:pw@127.0.0.1`, `127。0。0。1` (ідеографічні крапки). Порожній `Location` дає `TooManyRedirects` → `backend_error` (4 запити).
- **Нова поведінка `binance_import`:** якщо завантаження не вдалося, код повертає 1, файл не пишеться, `file` не ставиться, а `_save` виконується, тож наступний `fetch` бере новий URL. Тести на 403 → `auth` і на відмову від loopback перевіряють і те, що нічого не записано, і `hits == [URL]`. Тести впали б, якби код зберігав тіло помилки або йшов за редиректом. `sys.path` перенесено на рівень модуля, `import bybit_import` у гілці `import` працює так само.
- **Ослаблені тести:** у `git diff origin/main -- tests/` немає жодного видаленого чи послабленого `assert` / `pytest.raises` / `approx`.
- **Класи з ретроспективи:**
  1. *Неправильний вхід:* зонд на 23 значення `Location` через `Http(follow_redirects=True)` (провідні нулі, повноширинні та ідеографічні символи, `xn--`, порт 99999, незакритий `[`, `\x00`, сирі байти `\xff`, порожній рядок, пробіл, зворотні скісні, userinfo). Знайдено пп. 1–2, решта дає `backend_error` або безпечний перехід на публічний хост.
  2. *Час і перезапуски:* `fetch` — разова команда без таймера, health не підключено (`health=None`). Якщо процес убити між `write_bytes` і `_save`, лишиться файл без запису в стані, і наступний `fetch` перезапише його під тим самим ім'ям. Так було й до зміни, нового ризику нема.
  3. *Старий стан:* див. п. 4.
- `make lint`: чисто. Тести, що покривають зміну (`test_http_headers_redirects.py`, `test_binance_import_download.py`, `test_network_boundary.py`, `test_spot_book_fold_script.py`, `test_verify_pm_sports_redirects.py`): 54 passed.

Зонди: `~/.cache/tradedesk-agents/critic_probe_598/probe.py` (усі `Location` через `Http`) і `probe2.py` (де саме виникає кожен із двох винятків).

## Раунд 2

**Вердикт: approve.** Обидва блокери закрито, захист із пункту 597 не ослаблено, відносні редиректи працюють.

Об'єкт: `git diff` у `src/tradedesk/core/http.py` (`_refuse_unsafe_redirect`), `tests/test_http_headers_redirects.py` і `docs/changes/2026-12-09-redirect-defects-598.md`.

### Що перевірено самостійно

1. **Блокер 1 (`xn--`) закрито.** `httpx.URL(location)`, `location.host`, `join` і `url.host` тепер стоять в одному `try`, який ловить `(httpx.InvalidURL, UnicodeError)`. Повторний запуск `probe.py` дає для `https://xn--/x` результат `backend_error: malformed redirect Location refused (IDNAError …)`, `hits=1`. Нові зонди (`probe3.py`) теж дають `backend_error` і жодного винятку назовні: `//xn--/x` (протокол-відносний), `https://xn--a.xn--/x`, `https://xn--ls8h.la/x` (`InvalidCodepoint`, підклас `IDNAError`). У жодному з 56 `Location` (`probe.py` і `probe3.py`) і 4 випадків `probe4.py` не було рядка `RAISED`.
2. **Блокер 2 (`https:\\127.0.0.1/x`) закрито.** Перевірка `scheme and not host` робиться на розібраному `Location`, як у `httpx.Client._redirect_url`, а не на URL після `join`. Зонд дає `backend_error … (scheme without a host)`, `hits=1`. Так само відмовлено для `https:///x`, `https:127.0.0.1/x`, `http:/x`, `http:x`, `mailto:`, `javascript:`, `c:/x`.
3. **Захист 597 не ослаблено.** Рядки 128–135 (короткий IPv4, не-global IP, `localhost`, лише https) не змінено, нова умова лише додає відмови. Зонди підтверджують відмову для `HTTPS://127.0.0.1`, `//127.0.0.1/x`, `https://evil.com@127.0.0.1`, `[::1]`, `[::ffff:7f00:1]`, `[fe80::1%25eth0]`, `169.254.169.254`, `LOCALHOST.`, `0`, `ftp://`, `127。0。0。1`. Ланцюг редиректів обмежено, як і раніше: `//`, `?q=1`, `#frag` дають `TooManyRedirects` → `backend_error` після 4 запитів.
4. **Відносні редиректи працюють.** Новий `test_relative_redirect_followed` (`/storage/obj?sig=1`) проходить. У зонді за редиректом іде також `x/y`, `../../etc`, `///x`, `/\127.0.0.1/x`: усі ведуть на вихідний хост `example.test`, і це безпечно.
5. **Хук і httpx бачать той самий `Location`.** Якщо заголовків `Location` два, обидва читають значення, з'єднане через кому (`probe4.py`). Злитий рядок або відхиляється (коли першим іде loopback чи схема без хоста), або йде на публічний хост першого значення. Відхилення між хуком і реальним переходом нема.
6. **Тести впали б без виправлення.** `xn--` без `try` дав би `IDNAError` замість `ProviderError`, зворотні скісні без `no_host` дали б `reason == "config"`, а `https:///x` дав би 200 і жодного винятку. Видалених чи послаблених `assert` / `pytest.raises` / `approx` у `git diff origin/main -- tests/` нема, а `ALLOWED_SCRIPTS` лише посилено.
7. **Файл змін** тепер описує `xn--` і форму «схема без хоста» (зауваження 3 з раунду 1 закрито).
8. `make lint`: чисто. Тести, що покривають зміну (`test_http_headers_redirects.py`, `test_binance_import_download.py`, `test_network_boundary.py`, `test_spot_book_fold_script.py`, `test_verify_pm_sports_redirects.py`): 58 passed.

### Класи з ретроспективи

1. *Неправильний вхід:* 56 `Location` у `probe.py` і `probe3.py` плюс 4 випадки з дубльованим заголовком у `probe4.py`, серед них нові (порожній хост з різними схемами, протокол-відносні, userinfo в обидва боки, `%`-кодований хост, zero-width space, таб, URL довжиною 100 000 символів, емодзі-punycode, дубльований заголовок). Винятків назовні нема, у `config` не потрапив жоден.
2. *Час і перезапуски:* хук без стану, зміна його не торкається. Для `binance_import` висновок раунду 1 лишається в силі.
3. *Старий стан:* зміна в `core/http.py` нового стану не вводить. Зауваження 4 раунду 1 (старі `trades_*.csv` з тілом помилки) лишається необов'язковим і не блокує.

### Знахідки

1. Не блокує, з'явилося до цієї зміни. Хук пропускає `https://%31%32%37.0.0.1/x`, бо `%`-кодований хост не розпізнається як IP. Я довів, що на `127.0.0.1` такий редирект не потрапить: `socket.getaddrinfo('%31%32%37.0.0.1', 443)` дає `Name or service not known`, а httpcore передає хост резолверу без декодування. Тобто це збій мережі, а не обхід захисту. Дій не потрібно.

Нові зонди: `~/.cache/tradedesk-agents/critic_probe_598/probe3.py` (33 нові `Location`) і `probe4.py` (дубльований `Location`).
