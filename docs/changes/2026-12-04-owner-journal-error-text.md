# 04.12 — причина «журнал не прочитано» без тексту журналу (пункт 549)

Джерело: «Не блокує», останній розділ [рев'ю C пункту 546](../reviews/2026-12-04-pm-owner-traded-sensitivity.md).

- `scripts/pm_gap_paper_report.py`, `load_owner`: причина «не перевірено» в обох гілках (`connect` і читання `journal`) тепер лише `журнал не прочитано (<тип винятку>)`, без тексту повідомлення SQLite. Раніше для невалідного UTF-8 у `journal.symbol` / `tags` повідомлення («Could not decode to UTF-8 column 'tags' with text '…'») цитувало вміст поля власника, і воно потрапляло у звіт вердикту, який комітиться в git.
- Обіцянка «never raises» для цього випадку тримається: помилка декодування — `sqlite3.OperationalError`, її ловить наявний `except sqlite3.Error`; вердикт пише «не перевірено», а не «0».
- Тест `test_owner_journal_error_never_quotes_the_journal_text` у `tests/test_pm_gap_report.py`: маркер у `tags` через `CAST(x'…' AS TEXT)` з байтом `0xff`; маркера нема ні в причині, ні у вердикті. На старому коді падав (причина була `… (OperationalError: Could not decode to UTF-8 column 'tags' with text 'OWNER-PRIVATE-NOTE�')`). Наявний тест (`startswith("журнал не прочитано (OperationalError")`) проходить без змін.
- Числа, правило вердикту, зареєстровані T0 і тижневий звіт не змінено.
