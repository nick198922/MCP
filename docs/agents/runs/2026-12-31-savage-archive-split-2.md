**Крок:** standing-improvements п. 656 (усі пріоритетні пункти Savage, x-traders, spot-book, options-playbook заблоковані або на паркованих гілках).

**Результат:**
• Картка savage-system: 1 000 976 → 452 665 байт (ціль < 0.6 МБ досягнуто).
• 233 рядки (10 блоків: нотатки п. A і закриті підпункти «Прогресу») перенесено дослівно в `docs/history/SAVAGE-SYSTEM-archive.md`, на місці кожного — рядок-вказівник.
• `- [ ]` 14 → 14, `- [x]` 13 → 13; реєстрації й відкриті пункти на місці; конфліктів із гілками savage-daily-recon-late і p16 немає (3-way merge без конфліктів).
• `make lint` і `make test` (14 870 passed), docs_links 0 битих.

**Критик:** C (Sonnet) — approve, блокерів немає ([рев'ю](../../reviews/2026-12-31-savage-archive-split-2-C.md)).

**Далі:** `owner`; нових питань немає.
