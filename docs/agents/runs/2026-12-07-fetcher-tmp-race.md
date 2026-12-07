**Крок:** p/поповнення картки standing-improvements: усі картки власника чекають дати чи рішення, п. 4 плейбука порожній, п. 3 profit-search — ліміт раз на 7 днів; узято пункт 583 з «Неблокуючих зауважень критика».

**Результат:**
• `Fetcher.one` у `scripts/verify_liquidation_flush.py` писав через спільний `.tmp`: два процеси на одному кеші давали `FileNotFoundError` на другому `replace`.
• Тепер ім'я `<stem>.<PID>.<uuid8>.tmp`, при збої файл видаляється; маска `*.json` його не бачить.
• 4 нові тести (`tests/test_verify_liquidation_flush_fetcher.py`), на старому коді 3 падають; `make lint` чисто.
• Повний `make test` показав один збій (модульний виклик `itertools.count()` у `test_scripts_import_safe`); лічильник замінено на uuid, цей файл і сусідні тести (36) проходять. Повний прогін після правки не повторювався; його повторить лаунчер.

**Критик:** C — approve ([рев'ю](../../reviews/2026-12-07-fetcher-tmp-race.md)); неблокуюче: осиротілий `.tmp` після kill.

**Далі:** `owner`. У BACKLOG додано відкритий рядок про той самий `.tmp` у `common_helpers.write_json`.
