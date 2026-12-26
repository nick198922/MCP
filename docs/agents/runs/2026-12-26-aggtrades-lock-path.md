Детектор Savage тепер зможе брати POC перпа з архіву aggTrades (lock-файл і кеш виправлено).

**Крок:** усі пункти Savage заблоковані або чекають (п. 3 — `Q-20261209-1`, п. 4 — тригер нових угод, п. 7 за 26.12 вже записано, наступна звірка 28.12); решта карток власника — також (x-traders п. 2: архіви вичерпано; scout — партія 23 була 24.12). Поповнено стандартні покращення: пункт 621.
**Результат:**
• Причина: `.lock` і кеш aggTrades належать `tdagent`, а юніти детектора працюють від `tradedesk`.
• Код: резервний lock у каталозі користувача, `_check_writable` з чітким `config`-повідомленням, читання з кешу без lock.
• Юніти: чотири `tradedesk-savage-detector-*.service` отримали власний `TRADEDESK_AGENTS_CACHE_DIR` (`~/.cache/tradedesk-detector`).
• `make lint` чистий, `make test`: 14335 passed, 3 skipped.
**Критик:** C, approve ([огляд](../../reviews/2026-12-26-aggtrades-lock-path.md)); три неблокуючі зауваження внесено в BACKLOG (права lock, ріст кешу ≈ 6.5 ГБ/рік, `RuntimeError`).
**Далі:** `owner`. Після злиття перевірити перший рядок `backfill` детектора: `perp_block_source=aggtrades_um`, без `perp_block_poc_aggtrades` у `missing`.
