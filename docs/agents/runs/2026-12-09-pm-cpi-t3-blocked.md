**Крок:** p, пункт 486: запис `T-3.json` релізу CPI 10.12. Межа злиття 09.12 12:00 UTC; запасний виконавець за п. 7 реєстрації — власник (або Claude в сесії від `tradedesk`).

**Результат:**
• `T-3.json` **не записано**: сканер не працює з сесії агентів (`tdagent`): `PermissionError` на `/home/tdagent/.local/state`; БД колектора в `/var/lib/tradedesk-mcp` теж недоступна. Іншого `--root` не брали: це зіпсувало б перевірку кроку 487.
• Файлів, рядка журналу й таблиці нема; sha256 нема.
• Побічно: невдалий `git fetch` по SSH («Host key verification failed») обнуляє `FETCH_HEAD`, і сканер відмовляє «origin/main may be stale»; `git fetch` по HTTPS працює. Записано в `docs/agents/expertise/quant.md`.

**Критик:** не залучався (за п. 486 до злиття рев'ю нема).

**Далі:** `owner`. Потрібна дія до 09.12 12:00 UTC (інакше «пропуск T−3»): у сесії `tradedesk` `git fetch origin main`, далі `uv run python scripts/pm_cpi_forward.py --stage T-3 --release 2026-12-10`, копія в `docs/forward/pm-cpi/2026-12-10/`, рядок журналу, PR. M0 = `39cd34d9d9c0`. Це Q-20261203-2.
