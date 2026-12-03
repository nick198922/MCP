# Рев'ю C · 2026-12-03 · `contract_risk`: `open_source` звіряється з Etherscan V2 (пункт 521)

Предмет: незакомічений diff у клоні агентів (`analytics/contract_risk.py`, `tools/onchain.py`, `tests/test_contract_risk.py`, новий `tests/test_contract_risk_etherscan.py`, `README.md`, `docs/PARITY.md`, `docs/BACKLOG.md`, картка standing-improvements, `docs/changes/2026-12-03-contract-risk-etherscan.md`).

**Вердикт: approve.** Блокерів нема. Зауваження нижче не блокують злиття.

## Що перевірив сам

- `make lint` чисто (ruff check + format).
- `pytest -n 4` для `test_contract_risk.py`, `test_contract_risk_etherscan.py`, `test_contract_risk_solana.py`, `test_honeypot_is.py`, `test_tools_never_raise.py`, `test_tools_envelope_shape.py`, `test_server.py`, `test_docs_tools_check.py`, `test_evm.py`, `test_yields.py`: 280 passed.
- Прочитав усі шляхи до pass. `cross_check_source` бере гірший вердикт за `_RANK` (pass < unknown < fail), тож відповідь Etherscan може вердикт GoPlus лише понизити. Відсутність відповіді Etherscan лишає вердикт GoPlus без змін. Отже **нового шляху до хибного pass нема**: pass виходить лише тоді, коли GoPlus дав pass, а Etherscan або підтвердив його, або не відповів. Другий випадок збігається з поведінкою `origin/main`, регресії нема.
- Форми відповідей Etherscan. `source_code` у провайдері сам відкидає `status` "0" (через `_body_check`), «No records» з `result: []`, не-список і не-об'єкт (`backend_error` → `guard` → `missing`). `parse_etherscan_source` дає True лише для непорожнього `SourceCode` разом з ABI, відмінним від тексту «not verified». False дає лише точна пара «порожній код + цей текст». Решта (None, не-dict, `SourceCode: None`, код разом з «not verified», порожній ABI) дає unknown, і тест `test_parse_reads_only_explicit_answers` це покриває. Ця логіка суворіша за `analytics/evm.py:224`, де `verified = bool(code) and abi != NOT_VERIFIED_ABI` і тексту ABI не потрібно, і це правильно для фільтра.
- Ключ. Він іде лише в `params` запиту. `Evidence.args` будуються без нього, а `Http` отримує його в `secrets` (`runtime.py:170`). Тест `no_key_anywhere` перевіряє весь конверт, зокрема на шляхах 503, NOTOK/auth і порожнього `result`. Без ключа `_need_key` кидає `config` ще до запиту, і тест зі шпигуном підтверджує, що запиту нема.
- Винятки. Виклик загорнуто в `b.guard`. `int(chain_id)` рахується до `guard`, але `chain_id` береться лише з `cr.CHAINS`, де всі значення числові рядки, а Solana повертається раніше. `parse_etherscan_source` і `cross_check_source` не кидають на будь-якому вході.
- Мутаційна стійкість (оцінив, читаючи тести; код не правив). Якщо замінити «гірший» на «кращий», впаде `test_disagree_goplus_pass_etherscan_not_verified_fails`. Якщо трактувати `es is None` як fail або unknown, впадуть `test_no_etherscan_answer_keeps_goplus_verdict` і `test_tool_without_key_...`. Послаблення розбору впаде на `test_parse_reads_only_explicit_answers`.
- Документи відповідають коду: TTL 3600 с, 2 запити/с, «13 тестів» (6 чистих + 7 інструментних), опис інструмента англійською, README, PARITY, BACKLOG. Кількість перевірок («25») не змінилася, бо нової перевірки не додано.

Чого не перевіряв: живого виклику з ключем (у клоні агентів ключа нема), а також твердження, що всі 13 тестів падають на `origin/main`.

## Чи прийнятно лишати вердикт GoPlus, коли Etherscan не відповів

Так, і ця асиметрія з honeypot.is обґрунтована:
1. honeypot.is дає незалежне *поведінкове* вимірювання (симуляцію продажу), якого GoPlus не має. Тому без нього чотири перевірки справедливо не можуть пройти. Статус verified-коду натомість є детермінованим публічним фактом, який GoPlus сам бере з експлорерів. Etherscan тут дубль того самого факту, а не новий вид доказу.
2. Якби без відповіді ставили unknown, критична перевірка (`severity: critical`) ніколи б не проходила без ключа чи при rate-limit, і `overall` став би unknown для кожного EVM-токена. Фільтр перестав би розрізняти токени, а в безпеці ми б нічого не виграли порівняно з `main`.
3. Деградацію видно: є запис у `missing` (`open_source` / `etherscan` / причина), попередження «rests on GoPlus alone», `source_verification.available: false` і `sources.etherscan.verdict: unknown`.

Ризик лишається один, див. зауваження 3: тиха системна деградація, коли ключ відкликано, а `overall` і далі буває pass.

## Зауваження

1. **Низька. Розпізнавання «not verified» спирається лише на зразок із документації.** У `tests/fixtures/` нема живої відповіді Etherscan для неверифікованої адреси: живий файл 2026-11-22 містить лише verified. Якщо справжній текст ABI відрізняється (крапка, інший регістр, інша мова), явне «not verified» стане unknown. Це безпечний бік (pass від GoPlus опуститься до unknown, а не до pass), але тоді перехресна перевірка не валитиме закритий код, а `overall` для таких токенів буде unknown із загадковим попередженням «not recognised». **Виправлення (після злиття, на службі):** окрім USDC, викликати `contract_risk` або `onchain_contract_source` на відомо неверифікованому контракті будь-якої з семи мереж, зберегти тіло відповіді в `tests/fixtures/etherscan_v2_live_<дата>.json` (з датою й джерелом) і додати тест на ньому.

2. **Низька. Хибний critical fail на мережах, де код верифіковано не в Etherscan.** Для chainid 43114 Etherscan V2 означає Snowscan. Контракт, верифікований лише на Routescan/Snowtrace, Sourcify чи Blockscout, Etherscan назве «not verified», тоді як GoPlus може дати `is_open_source=1`. Результат: `open_source` fail (critical) і `overall` fail. Розбіжність видно в `warnings`, і напрям консервативний, тож це не блокер. Але власник може відкинути нормальний токен, не розуміючи причини. **Виправлення:** одне речення в описі інструмента й у `docs/changes/…`: «Etherscan's 'not verified' covers Etherscan-family explorers only; source verified only elsewhere (Sourcify, Blockscout, Routescan) fails here — check the disagreement by hand». У тексті попередження про розбіжність варто дописати ту саму підказку.

3. **Інформаційне. Тиха системна деградація.** Якщо ключ відкличуть або закінчиться денний ліміт, кожен виклик тихо повертатиметься до режиму «лише GoPlus». Слід лишиться тільки в `missing` і `warnings` окремих відповідей. Пропозиція на майбутнє, не в цей PR: стежити за `etherscan` у `system_health` (там уже є лічильники збоїв за провайдером) як частину живої перевірки після злиття. Пункт 12 у `docs/changes` уже просить перевірити USDC на службі, цього достатньо.

4. **Інформаційне. Кеш «not verified» на 1 год.** Щойно верифікований контракт до години лишатиметься fail. Напрям консервативний, правка не потрібна.

5. **Інформаційне. Назва поля в `missing`.** Запис `missing.field = "open_source"` при вердикті pass (від GoPlus) можна прочитати як «перевірка open_source відсутня». `detail` і `warnings` це пояснюють, тож правка не обов'язкова. Якщо колись чіпатимете цей код, точнішою назвою поля було б `open_source.etherscan`.

## Безпека й інваріанти

Коду ордерів нема, `execution/` не зачеплено. Мережа йде лише через наявний провайдер і `Http`. `analytics/` лишається чистим (без I/O, час не потрібен). Текст відповіді Etherscan назовні не відлунює: у вихід потрапляють лише прапорці й адреса implementation, яка проходить через `_addr` (лише валідна EVM-адреса). Нового інструмента нема, тож `EXPECTED_TOOLS` не змінюється.
