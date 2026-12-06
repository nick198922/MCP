# Рев'ю C: панель — loopback без ключа лише з loopback-`Host` (пункт 575)

Дата: 2026-12-06. Об'єкт: незакомічений diff (`scripts/dashboard.py` `access()` + `LOOPBACK_HOST`, `tests/test_dashboard.py`, `docs/changes/2026-12-06-dashboard-host-allowlist.md`, HANDOFF / BACKLOG / картка постійних поліпшень). Джерело задачі: знахідка 1 [рев'ю пункту 574](2026-12-06-journal-refresh-origin.md).

## Вердикт: approve

Блокерів немає. Виправлення закриває DNS rebinding: під час rebinding браузер сам підставляє в `Host` ім'я атакувальника (`Host` — заборонений для сторінки заголовок), тож тепер такий запит іде шляхом ключа / cookie, а cookie `td_key` прив'язана до нашого хоста й чужій сторінці недоступна. Знахідки нижче мають severity low або info і злиттю не заважають.

## Що перевірив сам

- `make lint`: ruff check і format без зауважень.
- `uv run pytest -q tests/test_dashboard.py -k "access or host or journal_refresh"`: 33 passed.
- Тести справді ловлять регрес: на старому коді `access("127.0.0.1", [("Host", "evil.example:8090")], "", None)` повертав `"ok"`, а нові `test_access_loopback_foreign_host_denied`, `test_handler_get_foreign_host_denied` і `test_journal_refresh_post_foreign_host` чекають `deny` / 401.
- Обхідні варіанти я прогнав через `access()` сам (клієнт `127.0.0.1`, без ключа).
  - Відмова: `localhost.`, `127.0.0.1.` (крапка в кінці), `127.0.0.1:`, `[::1]:`, `0.0.0.0:8090`, `127.1:8090`, `2130706433`, `[::ffff:127.0.0.1]`, `foo.localhost:8090`, `user@localhost`, `LOCALHOſT`, `localhost:8090, evil.example`, два `Host` (`evil.example` + `127.0.0.1`) у будь-якому порядку.
  - Пропуск: `LOCALHOST:8090`, `127.0.0.1:99999`, `localhost\t`, `127.0.0.1:8090\n` (пробіли й переноси зрізає `.strip()`), а також `127.0.0.1:٨٠٩٠` (див. знахідку 1).
- Регресій для локальних викликів немає. `scripts/server/15-dashboard.sh`, `23-tailscale.sh` і `dashboard-check.sh` звертаються до `http://127.0.0.1:8090`, curl шле `Host: 127.0.0.1:8090`. `scripts/dashboard-open.sh` відкриває `http://localhost:$PORT`, а порт може бути будь-яким, тож `TRADEDESK_DASHBOARD_PORT` теж працює. Інших клієнтів `/status.json` і `/journal/refresh` у `scripts/` немає: `journal_refresh.py` лише запускається кнопкою.
- Шлях через Tailscale не змінився: запити з `PROXY_HEADERS` і далі не проходять першу гілку, логіку ключа й cookie не чіпали, і старий тест `test_access_by_key_link_then_cookie` проходить.
- POST узгоджений із GET. `do_POST` спершу викликає `access(..., "", key)` (ключ із посилання для POST не приймається), а `same_origin()` перевіряє далі. Під rebinding `Origin` і `Host` збігалися б (`evil.example:8090`), тож `same_origin()` такий запит пропускав. Тепер його відсікає `access()`, і саме це закриває знахідка 1 рев'ю 574. Тест POST з cookie ключа й чужим `Host` (303, refresh стартує) підтверджує, що шлях ключа працює.
- Інваріанти CLAUDE.md не зачеплено. Це скрипт панелі, а не MCP-інструмент: мережевих викликів, ордерного коду й секретів у diff немає. Запис `docs/changes/` є, HANDOFF і картку оновлено. Правка номера `575 → 576` у HANDOFF і BACKLOG для funding z-score правильна: у картці funding стоїть під 576. Іншого розширення обсягу немає.

## Знахідки

1. **low: `\d` у `LOOPBACK_HOST` приймає Unicode-цифри** (`127.0.0.1:٨٠٩٠` → `ok`). Через браузер це не використати: rebinding-сторінка не задає `Host`, а браузер нормалізує порт до ASCII. Але дозвільний список має бути точним. Виправлення: `(?::[0-9]{1,5})?` або `re.compile(..., re.ASCII)`, плюс один кейс у `test_access_loopback_foreign_host_denied`.
2. **low: тест кількох `Host` є лише на рівні `access()`.** Те, що справжній обробник передає обидва заголовки, тримається на поведінці `http.server`: `self.headers.items()` повертає дублікати. Я це знаю з бібліотеки, але тестом не перевіряв. Виправлення (необов'язкове): у `test_handler_get_foreign_host_denied` додати запит з двома `Host` через `putrequest(..., skip_host=True)` + `putheader("Host", "127.0.0.1:8090")` + `putheader("Host", "evil.example")` і чекати 401.
3. **info: `X-Forwarded-Host` не входить у `PROXY_HEADERS`, а `same_origin()` йому довіряє.** Ця поведінка була й до 575: локальний запит з `Host: 127.0.0.1` і `X-Forwarded-Host: x` проходить `access()`, і тоді `Origin: http://x` вважається своїм. Браузером цього не використати: власний заголовок викликає CORS preflight, а `OPTIONS` сервер не обслуговує (501), тож запит не піде. Процес на самому сервері й так має повний доступ. Змін не вимагаю. Якщо колись додаватимуть `do_OPTIONS`, `x-forwarded-host` треба внести в `PROXY_HEADERS`.
4. **info: Chrome-імена `*.localhost` і `0.0.0.0` тепер отримують відмову.** Це свідомо обережна поведінка. Власник відкриває панель через `localhost:$PORT`, тож це його не зачіпає. Якщо колись знадобиться інше ім'я для тунелю, розширювати треба `LOOPBACK_HOST`, а не послаблювати перевірку.
