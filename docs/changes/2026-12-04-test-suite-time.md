# 2026-12-04 — швидший набір тестів (549)

Пункт 549 [постійної картки](../ideas/IDEA-20261102-standing-improvements.md). Лише `tests/`, жодного твердження не прибрано, нових `slow`/`skip` нема.

- Час за файлами (повний прогін із `--junitxml`, 432 с стіни, 2313 с сумарно по воркерах): найдорожчі `test_pm_cpi_forward` 434 с (підпроцеси дерева M0, не чіпали), `test_tool_failure_extra_14` 173 с, `test_setup_signals` 122 с (сканування префіксів, уже розбите), `test_tools_wrong_type_fields` 80 с (фаззер).
- `test_tool_failure_extra_14`, `_17`: еталонна відповідь (без зіпсованого рядка) рахується раз на процес і копіюється, як уже робили `_16` і `test_collector_bad_rows`.
- `test_hl_liq_magnet_recount`, `test_verify_pm_noarb_ladders`, `test_traders`: тимчасова база зі схемою — `PRAGMA synchronous=OFF` (111 DDL, кожен комітився з fsync: ~3 с на базу; так уже зроблено в `test_pm_gap*`, `test_liquidations`).
- До / після, кожен файл окремо (`uv run pytest -q <файл> --durations=0`, сервер під навантаженням ~6–7): extra_14 204.7 → 118.1 с; extra_17 27.0 → 16.0 с; hl_liq_magnet_recount 38.8 → 2.5 с; verify_pm_noarb_ladders 9.5 → 1.3 с; traders 14.6 → 8.6 с. Разом ≈ 295 → 147 с (сума часу окремих прогонів файлів).
- Повний `make test` після зміни: 12 629 пройшли, 3 пропущені, 496 с (load average наприкінці ≈ 9.5); до зміни ≈ 742 с тими самими тестами з `--durations=12`, але за іншого навантаження, тож різниця не вся від цієї зміни. [Рев'ю](../reviews/2026-12-04-test-suite-time.md): approve.
