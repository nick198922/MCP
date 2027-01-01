Форвард chase-split більше не перезаписує перше читання: `--stage forward` пише в `forward-<UTC>.txt`.

**Крок:** p/standing — усі пункти Savage заблоковані або в гілках (recon-noon, p16, own-agg-spot-calib); картка standing мала <3 відкритих, додано пункт 657 із «не блокує» рев'ю критика.
**Результат:**
• `scripts/verify_chase_split.py`: файл відкривається ексклюзивно (`open("x")`), повтор у ту саму секунду — код 2, `forward.txt` не чіпається.
• Тести: `test_script_forward_rerun_keeps_the_first_reading` (падав на старому коді), `test_script_blind_rows_carry_no_journal_r`.
• Мій запуск: `make lint` чисто; `make test` — 14 883 passed; одна помилка (дубль номера 654 у картці) виправлена перенумерацією на 657, `tests/test_idea_cards.py` — 6 passed. Повний `make test` після перенумерації не повторював.
**Критик:** C (Sonnet) — approve; два не блокуючі зауваження враховано в нотатці змін і BACKLOG (у звіті 15.01 брати найраніший `forward-*.txt` з рядком `decision:`).
**Далі:** owner. Лишається в звіті 15.01 назвати відкриті й `missed` угоди за групами.
