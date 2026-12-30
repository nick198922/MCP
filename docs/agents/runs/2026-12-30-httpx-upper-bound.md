**Крок:** standing-improvements, поповнення (п. 646): у картці лишався один пункт власника; Savage п. 7 за ніч уже закрито, решта пунктів Savage чекає (п. 10–14, форвард, сесія Claude).
**Результат:**
• `httpx>=0.27,<0.29` у `pyproject.toml` (стояв 0.28.1), `uv.lock` перегенеровано `uv lock --offline`: змінився лише рядок `specifier`.
• Закрито пункт BACKLOG «Неблокуючі зауваження критика» про `httpx` / `httpcore`; запис змін у `docs/changes/`.
• Перевірки: `make lint` чисто, `make test` 14791 passed, 3 skipped, `tests/test_deps_check.py` 15 passed.
**Критик:** не залучався (два рядки залежностей, без коду).
**Далі:** `owner`. Зміна `pyproject.toml` / `uv.lock` піде в перезапуск на сервері (див. пункт 469а).
