# Рев'ю C · 2026-12-03 · contract_risk: тест на застереження в описі (пункт 524)

**Вердикт: approve.**

Предмет: незакомічений diff у `tests/test_contract_risk_etherscan.py` і `docs/ideas/IDEA-20261102-standing-improvements.md` (рядок 524) та новий `docs/changes/2026-12-03-contract-risk-hint-closed.md`.

## Що перевірено самостійно
- `make lint`: чисто.
- `uv run pytest -q tests/test_contract_risk_etherscan.py`: 16 passed. Повний набір не запускався.
- `git diff origin/main --stat`: відстежувані зміни є лише в тесті й картці, коду в `src/` не змінено.
- Твердження про main правдиве: `git grep` по `origin/main` знаходить «if no verifier has the source, treat the code as closed» у `src/tradedesk/tools/onchain.py:299` і перевірку `treat the code as closed` у `tests/test_contract_risk_etherscan.py:184`; `git log -S` показує коміт `6d2b1f39` (пункт 522).
- Новий тест читає опис через `list_tools()`. Усі три підрядки (`only Etherscan's own verification database`, `Sourcify`, `check other verifiers by hand`) є в описі `contract_risk` (`onchain.py:185-187`), тож за читанням тест упаде, якщо застереження приберуть. Мутацію не запускав, бо код не редагую.
- Рядок 524 картки й запис у `docs/changes/` відповідають фактам; обидва посилання з рядка ведуть на наявні файли. Зауваження 1 і 2 з рев'ю пункту 522 цим закриті.

## Зауваження
Немає.
