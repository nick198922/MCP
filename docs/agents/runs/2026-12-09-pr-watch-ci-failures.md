**Крок:** p — партії власника порожні чи заблоковані; поповнення standing-improvements → пункт 599 (сторож PR пише червоні CI).

**Результат:**
• `scripts/pr_watch.py` дописує кожен червоний check у `pr_watch_ci_failures.jsonl` (PR, гілка, клас автора, sha, назва check; дедуп за PR+check+sha); режим `--ci-failures --since DAYS` рахує по тижнях і класах без токена й мережі.
• Лише назва check, не окремого тесту (потрібні логи — мережа).
• Лічильник — нижня межа: лише відкриті PR і останній коміт на тик.

**Критик:** C — approve, блокерів нема ([рев'ю](../../reviews/2026-12-09-pr-watch-ci-failures.md)). N1, N2 (биті байти у файлі, `cancelled` як червоне) додано в BACKLOG.

**Перевірено:** `make lint` чисто, `make test` — 13548 passed, 3 skipped.

**Далі:** `owner`. `scripts/automerge.py` перелічує `pr_watch.py` — PR, імовірно, чекає ручного рев'ю. Нових питань нема.
