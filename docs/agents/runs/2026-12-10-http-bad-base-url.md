`Http` з неправильним базовим URL (`https://xn--.com`) більше не кидає сирий виняток: це `config`, а поламаний `Location` у 3xx — `backend_error`.

**Крок:** e — пункт BACKLOG 331 (неблокуюче зауваження рев'ю 607). Усі картки власника заблоковані: spot-book (Q-20261209-1), playbook п. 4 (черга порожня), x-traders і profit-search (нема нових даних), структурні й постійні — за датами (487 з 10.12 15:00 UTC, 488 і 493 з 11.12). Крок d заборонений (profit-search-batch у межах 7 днів).
**Результат:**
• `core/http.py`: гілка `config` ловить `UnicodeError`; на клієнтах без редиректів стоїть легкий хук `_check_location` (без DNS), тож поламаний `Location` дає `backend_error` після одного запиту.
• Побічна зміна: `https://0177.0.0.1/x`, `https:///x`, `mailto:` на клієнті без редиректів — `backend_error`, а не `network` із повтором чи 3xx; описано в `docs/changes/`.
• Тести: нові в `tests/test_http_exceptions.py`; `make lint` чистий.
**Критик (C, Opus):** перший раунд — зміни (поламаний Location міг бути позначений як `config`); після виправлення — approve, примітка R1 враховано в `docs/changes/`. [Рев'ю](../../reviews/2026-12-10-http-bad-base-url.md).
**Далі:** `owner`. Відкрито без змін: пункт 332 (`httpx<0.29` і `uv lock` — власник у сесії).
