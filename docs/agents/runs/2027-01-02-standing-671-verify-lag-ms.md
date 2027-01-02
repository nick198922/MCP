Тримає лише частину боргу: `lag_ms` додано в 3 із 9 місць скриптів `verify_*`, решта 6 лишається без вимірюваного лагу.

**Крок:** p, постійна картка `IDEA-20261102-standing-improvements` (< 3 відкритих пунктів → поповнення; пункт 671, джерело — BACKLOG «Неблокуючі зауваження»). Картка Savage зайнята гілкою night11, решта власних карток заблоковані, крок d закритий 7-денним правилом (scout-batch-24 31.12).

**Результат:**
• Покладено лаг кожного денного файлу `metrics` у `verify_oi_liquidation_flush.py`, `verify_oi_flush_top100.py` і в `known_number` `verify_oi_depth_fragility.py` (через `scripts/_metrics_lag.py`).
• Таблиці подій перейменовано `events_oi_v3.json` / `events_oi_top100_v3.json`, щоб повторний прогін не взяв стару.
• Шість місць (`oi_depth_fragility:170`, `oi_turnover_short`, `toptrader_divergence`, `usde_funding`, `s3_modules`, `market_flow_reader`) не виправлено: там лише добові або 1h-бари, лаг у 5 хв виміряти нема чим.
• `make lint` чистий, `make test`: 15038 passed, 3 skipped.

**Критик C (Sonnet):** approve, 4 неблокуючі; два справжні дефекти (втрачені події на стику місяців без 5m-барів, падіння `known_number` без 1m-архіву) додано в BACKLOG. [Рев'ю](../../reviews/2027-01-02-verify-lag-ms-rest-C.md).

**Далі:** `owner`. Перед повторним прогоном `verify_oi_flush_universe_count.py` спершу `verify_oi_liquidation_flush.py --stage stage0`. Нових питань немає.
