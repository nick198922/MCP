Код форварду chase-split готовий і схвалений критиком; ворота n уже виконані, читання — 2027-01-15.

**Крок:** p/Idle — Savage-картка зайнята гілкою p16, тож взято незаблокований пункт «Код форварду (б)» картки demo-setups-depth.

**Результат:**
• `analytics/chase_split.py` (`fwd_*`), `--stage forward-count` і `--stage forward` у `verify_chase_split.py`; до 15.01 R і Δ не друкуються.
• forward-count (без R): 289 закритих, maker 165 / taker 124; ворота n (≥200, ≥60 у групі) уже виконані.
• `make lint` чисто, `make test` 14882 passed.

**Критик:** approve ([рев'ю](../../reviews/2026-12-31-chase-split-forward-code.md)); три неблокуючі зауваження внесено в BACKLOG (головне: forward.txt перезаписується — виправити до 15.01).

**Далі:** owner.
