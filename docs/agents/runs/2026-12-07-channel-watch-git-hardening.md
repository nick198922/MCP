**Крок:** постійна картка (рефіл, пункт 586): усі картки власника заблоковані часом, даними чи питаннями; пункт 4 плейбука порожній, `x-traders` без кварталів, `profit-search` п. 3 — ліміт 7 днів (batch19 04.12).
**Результат:**
• `scripts/channel_watch.py` `unsafe_staged`: тип об'єкта в індексі перевіряється `git cat-file -t` (тег, що загортає блоб, більше не проходить).
• Критик знайшов обхід через `refs/replace`; виправлено: `core.useReplaceRefs=false` у `GIT_SAFE`, `refs/replace` у `GIT_PLANTS` і чиститься в `reset_git_state`.
• Хуки / fsmonitor вже були закриті раніше (рядки BACKLOG 303 і 304 закрито як дублікати); рядок 300 лишається відкритим, доки дозволений `Bash(cp:*)`.
• Мої перевірки: `make lint` чисто, `make test` — 13187 passed, 3 skipped.
**Критик:** C, раунд 1 — зміни (replace-refs); раунд 2 — approve ([рев'ю](../../reviews/2026-12-07-channel-watch-git-hardening.md)).
**Далі:** owner. Нових питань нема.
