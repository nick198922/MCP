**Крок:** p, стале поліпшення (пункт 575, `IDEA-20261102-standing-improvements`): пункти options-playbook 4, x-traders 2 і profit-search 2 порожні або заблоковані, тож узято перший відкритий розблокований.

**Результат:**
• `access()` у `scripts/dashboard.py` пускає без ключа лише loopback із `Host` 127.0.0.1 / localhost / [::1] (будь-який порт). Чужий `Host` з loopback (DNS rebinding) дає 401.
• Запит без `Host` проходить. Проксі-шлях (Tailscale) не змінено.
• Тести: нові на `access()` і на справжньому обробнику (GET і POST).
• `make lint` і `make test` пройшли: 12982 passed, 3 skipped.
• У BACKLOG і HANDOFF виправлено номер «575» на «576» для hourly z-score.

**Критик:** C, approve ([рев'ю](../../reviews/2026-12-06-dashboard-host-allowlist.md)). Знахідку 1 (`\d` пускає не-ASCII цифри в порту) виправлено на `[0-9]`. Тест на два заголовки `Host` через обробник — необов'язковий, не додано.

**Далі:** `owner`. Після злиття перевірити: `curl -H 'Host: evil.example:8090' http://127.0.0.1:8090/status.json` має дати 401, а без заголовка — 200.
