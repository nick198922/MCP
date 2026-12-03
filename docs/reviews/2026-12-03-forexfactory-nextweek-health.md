# Рев'ю C: пункт 520, 404 на `nextweek` ForexFactory не рахується збоєм у health

Дата: 2026-12-03. Режим C (код). Предмет: незакомічений diff у клоні агентів: `src/tradedesk/core/health.py`, `src/tradedesk/core/http.py`, `src/tradedesk/providers/forexfactory.py`, `tests/test_macro_calendar.py`, новий `tests/test_forexfactory_health.py`, `docs/changes/2026-12-03-forexfactory-nextweek-health.md`, рядки в `docs/HANDOFF.md` і в картці standing-improvements.

**Вердикт: approve.**

## Що перевірено самостійно

1. `make lint`: чисто (ruff check і format).
2. Тести, що покривають зміну: `pytest tests/test_forexfactory_health.py tests/test_macro_calendar.py tests/test_core.py tests/test_alerts_health.py tests/test_assistant_snapshot.py tests/test_provider_lifecycle.py tests/test_macro_digest.py`: 120 passed, як і в записі змін.
3. Чи падають тести без зміни. Через заборону stash я відтворив стару поведінку плагіном pytest: `HealthRegistry.answered` підмінено на `error(name, "data_unavailable", …)`, тобто облік 404 як у старому `_fail`. Упали 4 тести, і саме ті, що мають падати: кешований 404 (`(1, 1, 1, 'down')`), 404 без кешу (`(4, 4, 'down')`), сценарій алерту (на старому обліку спрацьовує `FiredAlert` «forexfactory недоступний: 5 збоїв поспіль … HTTP 404») і `macro_calendar` (`(2, 1, 'degraded')`). Решта 7 — це охоронці регресії (404 на `thisweek`; 429/503/403/мережа/не-JSON на `nextweek`; 404 за замовчуванням в іншого провайдера). На старому коді вони теж проходять, і так має бути. Скрипт лежить поза клоном: `~/.cache/tradedesk-agents/review520/old_sim.py`.
4. Живцем через `Runtime` (`review520/live.py`): `this_week` 106 рядків; `next_week` двічі дає `data_unavailable` HTTP 404 (другий раз із кешу, запиту немає); health `forexfactory`: `ok`, calls 2, failures 0, `last_reason` None. Збігається із записом змін.
5. Інваріанти CLAUDE.md.
   - Інструменти не кидають винятків: `macro_calendar` і `assistant_paper` і далі обгортають `next_week` у `b.guard(...)`. Це той самий `ProviderError` `data_unavailable`, тож `missing` не змінився. Тест перевіряє `field == "calendar:nextweek"` і `reason`.
   - Мережа й далі йде лише через `Http`. `analytics/` не зачеплено. Одиниці не зачеплено.
   - За замовчуванням `expect_404=False`, а вмикає його тільки `ForexFactory.next_week`: я перевірив Grep-ом, інших викликів немає. `get_bytes` прапорця не має, тож для архівів нічого не змінилось.
6. Наслідки для health і алертів. Я пройшов усіх споживачів знімка health:
   - `ProviderHealth.status`: `answered` збільшує лише `calls`. Тому 404 сам по собі не дає ні `degraded`, ні `down`, а наявну серію збоїв не обнуляє.
   - `alerts/health.evaluate_health` дивиться лише на `status == "unknown"` і `consecutive_failures`. Хибного «недоступний» немає. Хибного «знову працює» після справжнього алерту теж немає, і це покриває `test_expected_404s_neither_raise_nor_clear_a_health_alert`.
   - Стислий `system_health` (`tools/system.py::_compact_health`): провайдер з `answered`-викликами не підпадає під `PROVIDER_UNUSED`, бо `calls` > 0. Під `PROVIDER_NO_ERRORS` він підпадає коректно, тож втрат немає.
   - Інших читачів `calls` чи `failures` з `HealthRegistry` у `src/` і `scripts/` немає. Збіги Grep-а в `calls_*`, `carry_paper_feed` і `book_walls_calibration` — це інші сутності.
7. Секрети. Деталь 404 на шляху `expect_404` проходить той самий `self.scrub(...)`, що й `_fail`: спершу `_unsecret` у `snippet`, потім `redact` з обрізанням до 200 символів. У health вона не пишеться взагалі, бо `answered` не зберігає деталь. Нового каналу витоку немає.
8. Документи. Запис `docs/changes/…` є, посилання в ньому на `changes/2026-11-03-provider-health-alert.md` і `verification/2026-11-02-mcp-reliability.md` існують. Рядок у HANDOFF звужує відкрите питання, а не закриває його. Описів MCP-інструментів зміна не стосується, тож README і PARITY оновлювати не треба. Зайвих змін поза пунктом немає.
9. Користь. Причина реальна: живий `degraded` 03.12 і ризик хибного Telegram-алерту, бо `assistant_paper` смикає `nextweek` кожні 10 хв, а без попереднього успіху вже перший 404 дає `down`. Рішення вузьке, ціна мала. Пункт варто було робити.

## Зауваження (жодне не блокує)

1. **Низька.** Постійна відмова `nextweek` тепер мовчить у health. Якщо ForexFactory перенесе чи прибере лише файл наступного тижня, а `thisweek` працюватиме, health лишиться `ok` назавжди. Сигнал є лише в `missing` у `macro_calendar` і в знімку асистента, а з цим 404 ми й так живемо пів тижня. Виправлення на майбутнє, якщо це колись станеться: рахувати `expect_404` збоєм у дні, коли файл уже точно має бути опублікований (наприклад, у суботу). Або додати рядок у бриф, коли `calendar:nextweek` відсутній довше 7 діб. Зараз не робити: даних про такий збій немає, а коментар у тесті (`from Sunday to mid-week`) розходиться з живим 404 у четвер 03.12. Тож розклад публікації ForexFactory нам точно не відомий, і жорсткий поріг за днем тижня був би вгадуванням.
2. **Низька.** Якщо провайдер має лише `answered`-виклики (сервер щойно стартував, а `thisweek` ще не викликався), він має `status: ok` з `last_ok_at: null`. Це узгоджено з docstring-ом `answered` і не впливає на алерти. Але «ok», коли жодних даних ще не віддано, читається трохи оптимістично. Виправляти не треба, бо `macro_calendar` завжди викликає обидва тижні разом.
3. **Інформаційно.** Шлях `expect_404` не має окремого тесту на очищення секретів. У ForexFactory секретів немає, а код дослівно повторює `_fail`, тож тест додавати варто лише тоді, коли `expect_404` увімкне провайдер із ключем.
