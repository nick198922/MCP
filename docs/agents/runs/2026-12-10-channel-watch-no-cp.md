**Крок:** p, постійна картка standing-improvements: усі картки власника чекають дати, рішення чи даних (партії options-playbook п. 4, x-traders пп. 2 і 5, profit-search п. 2 порожні; S3 на 100 угодах — 93 закрито), тож додано пункт 604 і взято його.

**Результат:**
• Аналізатор вотчера (`scripts/channel_watch.py`) більше не має `Bash(cp)` / `Bash(mkdir)`; картинки до `docs/library/img/<запис>/` копіює сам скрипт після `claude -p` (без `..`, симлінків, перезапису; ліміт 5 МБ).
• Єдине правило Bash в аналізатора — `show`; `DENIED` доповнено `~/.gitconfig`, `~/.config/git/**`, `~/.bashrc`, `~/.profile`, `~/.config/systemd/**` та теками відео.
• `make lint` чисто; `make test` — 13614 passed, 3 skipped; `tests/test_channel_watch.py` — 68 тестів (14 нових функцій).
• Не перевірено наживо: чи заборони `Read` діють на Grep / Glob і чи `show` відхиляє ланцюжок команд — лишилось у BACKLOG.

**Критик (C):** перший раунд — зміни (блокер: `head` / `wc` / `ls` обходили заборони читання секретів; плюс 4 зауваження), усе виправлено; повторне рев'ю — approve ([рев'ю](../../reviews/2026-12-10-channel-watch-no-cp.md)).

**Далі:** `owner`. Відкрито в BACKLOG: живий пробний `claude -p`, перехід на дозвіл `Write` лише в `docs/library/**`; `nightly_agents.sh`, `agents_audit.sh`, `agents_doctor.sh` теж дозволяють `head` / `wc` / `ls` (поза цим кроком).
