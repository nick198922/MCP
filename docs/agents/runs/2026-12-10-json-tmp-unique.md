Пункт 602 standing-картки закрито: решта записувачів JSON і SQLite у `scripts/` пишуть через унікальний `.tmp`, байти кешу не змінились.

**Крок:** p → картки власника заблоковані (черга без нових правил, архіви X без нових місяців, довге завантаження чекає на Q-20261209-1, скаут уже запускався 09.12; пункти 487 / 488 / 493 ще не настали). Поповнення standing-картки пунктом 602 із BACKLOG «Неблокуючі зауваження».
**Результат:**
• Хелпери `unique_tmp` і `replace_text` у `scripts/common_helpers.py`; `write_json` іде через них.
• 13 копій `verify_*` зі списку BACKLOG, `channel_backfill`, `dashboard` (2 місця) і `journal_refresh` переведено без зміни байтів; SQLite-гілка `verify_pm_noarb_ladders.extract` теж.
• `tg_send.write_env` не чіпали (файл налаштувань із токеном, не JSON).
• `make lint` чистий; тести змінених файлів проходять; `make test` — у перевірці координатора.
**Критик:** C (Sonnet) — approve, блокерів нема ([рев'ю](../../reviews/2026-12-10-json-tmp-unique.md)). Не блокує: ще кілька спільних `.tmp` поза пунктом (`coinglass_pull`, `traders_report`, `verify_smart_money`, `verify_put_skew`, `spot_book_fold`, `verify_spot_book_recon`) — записано в BACKLOG.
**Далі:** `owner`. Питань нових нема.
