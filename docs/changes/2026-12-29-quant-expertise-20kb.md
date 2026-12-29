# Файл досвіду кванта: 193 КБ → 16 КБ (пункт 633)

Пункт 633 [постійної картки](../ideas/IDEA-20261102-standing-improvements.md), квант 29.12, для критика B.

- `docs/agents/expertise/quant.md`: 150 рядків / 193 359 байт → 89 рядків / 16 371 байт (`wc -c`); перший рядок — правило бюджету з пункту. Нових фактів немає, код не змінено. Повний старий текст: `git show e57ee4c8:docs/agents/expertise/quant.md`.
- Факти лише картки Savage (≈ 131 тис. символів) перенесено **дослівно** скриптом (без переписування) у нову нотатку `docs/library/savage-streams/quant-methods.md` з номером старого рядка `(Lnn)` біля кожного абзацу; у `## Прогрес` картки `IDEA-20261219-savage-system.md` (після п. 14) — рядок-посилання. `scripts/savage_rules_rollup.py` читає з цієї теки лише файли `YYYY-MM-DD-*.md`, тож нова нотатка в зведення не потрапляє.
- Факти інших карток не переносились: пошук характерних рядків (назви скриптів, функцій, чисел) показав, що вони вже є в картках або звітах (колонка «Де тепер»).
- Розбіжностей із кодом не знайшлося (звірено ліміти `runtime.py`, `FUNDING_PAGE`, `KLINES_PAGE`, функції `scripts/common_helpers.py`). Прибрано суперечності всередині старого файла: L17 дослівно повторював L16; нотатки «`stream_helper.py` без `crop`» / «округлення до 0.1» вже позначено застарілими в самому L143 (переїхали дослівно разом із ним).
- BACKLOG: у рядку «файл досвіду кванта — бюджет у байтах» частину `docs/` закрито; частина `.claude/agents/quant.md` лишається Claude в сесії.

| Старі рядки | Що там було | Де тепер / чому прибрано |
|---|---|---|
| L1–5 | заголовок, історія засіву 06.12 | стислий заголовок; історія засіву застаріла (є в git) |
| L9–15, L19–50 | джерела даних, кеші, пастки архівів, БД | §1 стисло; точні лічильники покриття spot (2018–20) і імена кешів окремих карток — у картках `docs/ideas/IDEA-20261025-xs-anchor-nearness-high-short.md` і `docs/ideas/IDEA-20261029-weekend-idio-reversal-alt-perps.md`; покриття OI/глибини — `docs/ideas/IDEA-20261206-oi-depth-fragility.md` |
| L16, L18, L55, L134–143, L148–150 (і хвости L53, L63, L77, L96, L112) | архів стрімів Savage (кадри, t0, біржа, Notion, `savage-tools/`), п. 1, 3, 4, 5, 7, 10, 12, 13, C, C2, мітки | `docs/library/savage-streams/quant-methods.md`, розділи «A. Архів стрімів», «Таблиця угод, п. …», «C, C2»; посилання в `## Прогрес` `IDEA-20261219-savage-system.md` |
| L17 | дубль L16 | прибрано (дубль) |
| L51 | book walls p2 | загальні пастки колектора — §1 і §4; прогін і числа — `docs/verification/2026-12-24-book-walls-p2.md`, `docs/ideas/IDEA-20261114-book-walls.md` |
| L52–54, L85–86, L88 | демо: S16, planned R, S14 1d, S38 n100, темп S28/S40/S17, протокол v2, хронометраж | §3 (скрипти й пастки); історія й числа — `docs/ideas/IDEA-20261030-demo-setups-depth.md` і звіти `2026-12-09/17/22/23/26-*`; дрібниці одного закритого пункту (`pairwise_corr` S16, хронометраж 22.12) застаріли |
| L56 | X-traders: перевірка `done_months` | картка `IDEA-20261113-x-traders.md` (є `x_archive_status.py`); у §6 — одне речення |
| L57 | channel watch | §1 стисло |
| L61–78 | пагінація, кеш, ліміти, `Path.home()`, CoinGlass | §2 стисло; деталі одиничних прогонів Savage — у нотатці Savage |
| L79–84 | хелпери статистики | §3 |
| L87 | condor 8j | картка `IDEA-20261031-structural-edges-depth.md` і `docs/verification/2026-12-26-condor-invalid-entries.md`; §6 — посилання |
| L89 | pm-cpi від `tdagent` | картка `IDEA-20261028-pm-cpi-brackets-vs-nowcast-forward.md` (`FETCH_HEAD`, `--stage vrows`); загальна пастка SSH — §2 |
| L93–118 | пастки критика | §4 стисло (злито дублі) |
| L122–128 | одиниці | §5 |
| L132–133, L144–145 | закриті напрями | §6 |
| L146 | options playbook, порожня черга п. 4 | картка `IDEA-20261114-options-playbook.md` (4.10–4.14) і `docs/changes/2026-12-2{6,8}-options-playbook-item4-empty.md`; §6 — одне речення |
| L147 | демо vs плацебо, ◯ за потужністю, партії profit-search 23–26 | §6 стисло; деталі — `docs/ideas/IDEA-20261111-profit-search.md`, `IDEA-20261029-weekend-idio-reversal-alt-perps.md`, `IDEA-20261024-oi-confirmed-liquidation-flush.md`, `IDEA-20261025-funding-interval-cut-stress.md`, `docs/verification/2026-12-26-funding-cut-pool-count.md`; пастка епохи `1759276800000` — §2 |
