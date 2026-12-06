# Рев'ю (режим C): перевірка походження для POST `/journal/refresh` (пункт 574)

Предмет: незакомічений diff — `scripts/dashboard.py` (`same_origin()` і виклик у `do_POST`), `tests/test_dashboard.py` (3 нові тести, 6 випадків), `docs/changes/2026-12-06-journal-refresh-origin.md`. Джерело: знахідка 1 [тесту на злам панелі](2026-12-06-dashboard-breakin.md).

**Вердикт: approve** (з двома дрібними правками документації й тесту, які бажано внести в тому ж PR, і одним новим пунктом поза обсягом 574).

## Що перевірив сам

- `make lint` — чисто (ruff check + format).
- `uv run pytest tests/test_dashboard.py` — 156 passed.
- **Тести падають на старому коді:** окремим скриптом підняв `_Handler` з `origin/main:scripts/dashboard.py` і надіслав ті самі 4 крос-сайтові запити: усі чотири → `303`, оновлення запущено (`started=[1]`); у старому модулі немає `same_origin`, тож `test_same_origin_behind_proxy` впаде з `AttributeError`. Отже, нові тести справді ловлять регресію.
- **Легітимна кнопка «Оновити угоди» працює:** усі HTML-сторінки йдуть через `_send` з `Referrer-Policy: no-referrer`; за Fetch-специфікацією браузер тоді шле для POST-форми `Origin: null`, без `Referer`, і `Sec-Fetch-Site: same-origin` → `same_origin()` = True (перевірив викликом функції і тестом `test_journal_refresh_post_same_origin_still_works`). Форма в `block_journal_refresh` — звичайний `<form method='post'>` без `rel`/`referrerpolicy`, тож політика сторінки діє. `Sec-Fetch-*` браузери шлють лише на «потенційно довірені» адреси; і `https://…ts.net`, і `http://127.0.0.1` (тунель) такими є.
- **Обходи (зондував `same_origin()` напряму):**
  - `Origin: null` + без `Referer` з чужої сторінки: у сучасному браузері `Sec-Fetch-Site: cross-site` → False. У браузері без `Sec-Fetch-Site` (Safari < 16.4) → True; через проксі там лишається `SameSite=Lax`, а через тунель див. знахідку 1.
  - `Sec-Fetch-Site: same-site` (інший порт на 127.0.0.1, інша машина того самого tailnet) → False. Саме це й додає нова перевірка поверх `SameSite=Lax`, який між однаковими «сайтами» cookie пропускає.
  - Запит без жодного заголовка → True: браузер такого не надішле (POST завжди має `Origin` або `Sec-Fetch-Site`), а не-браузерному клієнту CSRF не потрібен: він сам мусить пройти `access()`.
  - `X-Forwarded-Host` від клієнта: `Origin: evil` + `X-Forwarded-Host: evil` → True, але чужа сторінка не може додати власний заголовок без CORS-preflight, а `OPTIONS` сервер не обробляє (501) → браузер запит не відправить. Обходу для CSRF немає; підробити може лише не-браузерний клієнт, якому це нічого не дає.
  - Порт, userinfo в `Referer`, невалідний IPv6, NFKC-символи в netloc, `Origin: NULL` у верхньому регістрі з чужим `Referer` → False; винятків немає (`ValueError` з `urlsplit` перехоплено).
- **Інваріанти CLAUDE.md:** це скрипт панелі, не MCP-інструмент; мережі не додано; ордерного коду немає; зовнішній текст (заголовки) лише порівнюється. Порядок перевірок правильний: `access()` (401) → шлях (404) → походження (403). Обсяг змін вузький, зайвого немає; запис у `docs/changes/` є.

## Знахідки

1. **[Середня, наявна до цього diff, поза обсягом 574] DNS rebinding обходить і `access()`, і нову перевірку.** `access()` пропускає будь-який loopback-клієнт без проксі-заголовків, не дивлячись на `Host`. На Mac із SSH-тунелем (`127.0.0.1:8090`) чужий домен, перенаправлений через DNS на `127.0.0.1`, з погляду браузера стає «своїм» походженням: `Sec-Fetch-Site: same-origin`, `Origin: http://evil.example:8090`, `Host: evil.example:8090`. `same_origin()` порівнює `Origin` з `Host`, який задає нападник, тож запит проходить. Гірше, сторінка нападника так само може GET-ом прочитати `/journal`, `/positions`, `/status.json`, бо це той самий «свій» origin. Chrome із Local Network Access частково це блокує, Safari й Firefox ні. Виправлення (окремий пункт стандартних покращень, розробник → критик C): у `access()` для loopback-гілки допускати лише `Host` зі списку (`127.0.0.1:<порт>`, `localhost:<порт>`, `[::1]:<порт>`, ім'я `*.ts.net` з конфігу), інакше `deny`; тест: loopback-клієнт з `Host: evil.example:8090` → 401 на GET і POST. Тоді й `same_origin()` може порівнювати з цим самим списком, а не з `Host`.
2. **[Низька, документація] Неточне «друга лінія поверх `SameSite=Lax`».** Для loopback і SSH-тунелю cookie не потрібна (`access()` пускає без ключа), тож там нова перевірка є **єдиною** лінією проти CSRF, а не другою. Виправити: у `docs/changes/2026-12-06-journal-refresh-origin.md` і в докстрінгу `same_origin()` додати одне речення: «для loopback/SSH-тунелю, де cookie не вимагається, це єдиний захист від CSRF; браузери без `Sec-Fetch-Site` там не захищені». Фраза докстрінга «access() has already admitted the caller» вводить в оману з тієї самої причини.
3. **[Низька, тест] Не покрито `Sec-Fetch-Site: same-site`.** Саме цей випадок (інший порт на loopback, сусідній вузол tailnet) нова перевірка додає понад `SameSite=Lax`, а в параметризації є лише `cross-site`. Виправити: додати `{"Sec-Fetch-Site": "same-site"}` і `{"Origin": "null", "Sec-Fetch-Site": "same-site"}` до `test_journal_refresh_post_rejects_cross_origin` (на старому коді обидва дадуть 303).
4. **[Інфо] Дублікати заголовків: береться перший.** `Origin: <свій>` + `Origin: evil` → True. Браузер `Origin` не дублює, тож це не вектор; дії не потребує.
5. **[Інфо] 403 віддається як JSON на HTML-форму.** У разі хибного спрацювання власник побачить сирий `{"error": …}` замість сторінки. Прийнятно для захисної гілки; за бажанням — коротка HTML-сторінка з посиланням назад на `/journal`.

## Відтворюваність

Скрипти критика (поза репозиторієм): `~/.cache/tradedesk-agents/review574/old_check.py` (старий код, 4 × `303 [1]`) і `~/.cache/tradedesk-agents/review574/new_check.py` (12 зондів `same_origin()`).
