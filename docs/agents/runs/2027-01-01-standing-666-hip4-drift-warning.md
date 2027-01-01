**Крок:** `IDEA-20261102-standing-improvements`, новий пункт 666 (поповнення: 661б чекає дати, 469а — власника). Savage: п. 7 зайнятий відкритою гілкою `daily-recon-0601`, решта пунктів чекає форварду, дати чи Claude в сесії; крок d заблокований (scout-batch-24 — 31.12); x-traders, options-playbook, spot-book-history — заблоковані.

**Результат:**
• `_log_skipped` у `collector/hip4.py` пише `warning`, коли всі непрострочені priceBinary 1d серії відкинуто як зіпсовані (дрейф формату `description`); часткове відсіювання лишається `info`.
• Два нові тести в `tests/test_hip4_collect.py`: повний прогін `collect_hip4` з дрейфом і три гілки рівня (дрейф, лише прострочені, частково збережені).
• `make lint` чистий, `make test`: 14 992 passed, 3 skipped.

**Критик:** C (Sonnet) — approve, без блокерів ([рев'ю](../../reviews/2027-01-01-hip4-drift-warning.md)). Неблокуюче: часткове відсіювання не піднімається до warning (прийнято в картці).

**Далі:** `owner`.
