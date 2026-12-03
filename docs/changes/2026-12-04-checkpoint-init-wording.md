# 2026-12-04 · Факт про INIT у CHECKPOINT і дата паперу асистента звірено з джерелами (пункт 525)

Пункт 525 [постійної картки](../ideas/IDEA-20261102-standing-improvements.md): незаблокувальні зауваження 1 [рев'ю C carry-init-reviewed-gap](../reviews/2026-12-03-carry-init-reviewed-gap.md) і [рев'ю C checkpoint-fact-wording](../reviews/2026-12-03-checkpoint-fact-wording.md). Лише документація: код, критерії, числа й вердикти не змінено.

- **`CHECKPOINT-2026-11-30.md`, «Факти на 01.12», п. 6:** уже звужено пунктом 516 (коміт `3c08201b`, позначка «уточнено 03.12»). Для INIT 22.11 там сказано, що ціни ніг виміряно правильно, а повторний вхід 26.11 обійшов фільтр колізії (описово) і розбирається окремо. Це збігається зі [звітом 28.11](../verification/2026-11-28-carry-b-init-gap.md) («Коротко», «Наслідок для 30.11»). Документ не змінено, щоб не дублювати позначку.
- **`BACKLOG.md` і `HANDOFF.md`:** до запису стану 25.11 «щонайраніше 10.12.2027» дописано «(02.12: 17.12.2027)». Джерело нової дати — [нотатка кванта 02.12](../verification/2026-12-02-assistant-paper-vs-sim.md).
- **Перевірка:** `tests/test_checkpoint_bands_match_doc.py`, `tests/test_docs_links.py`, `tests/test_checkpoint_report.py` — 140 passed; `make lint` чисто.
