**Крок:** standing-improvements п. 669 (Savage п. 7 — один скрипт звірки замість ≈ 100 одноразових); розробник → критик C.

**Результат:**
• `scripts/savage_daily_recon.py`: CLI `--start/--end/--levels/--prev-close/--json-out`, стан детектора й каналу автора, 1m Binance спот через `Exchanges`, sqlite `mode=ro` (стіни, ліквідації), підсумок `NEW_EVENTS: yes|no`.
• Живий прогін 01.01 17:55–18:19 UTC збігся з нотаткою #2574; `NEW_EVENTS: no`.
• 31 тест + реальний зразок у `tests/fixtures/`; `make lint` чисто, `make test`: 15030 passed, 3 skipped.
• Пункт 669 відмічено ✓; у п. 7 картки Savage і `docs/knowledge/savage-system.md` — речення про скрипт.

**Критик:** спершу changes requested (1 блокер: не-`ProviderError` і не-об'єктні рядки JSONL валили скрипт без `NEW_EVENTS`); виправлено + 4 тести, повторне рев'ю не запускалось — перевірено тестами. Неблокуюче (втрата частини барів при збої пагінації) — у BACKLOG.

**Далі:** `owner`. Нових питань нема.
