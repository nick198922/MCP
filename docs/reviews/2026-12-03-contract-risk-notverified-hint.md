# Рев'ю C · 2026-12-03 · contract_risk: підказка до «not verified» від Etherscan (пункт 522)

**Вердикт: approve.**

Предмет: незакомічений diff у `src/tradedesk/tools/onchain.py`, `tests/test_contract_risk_etherscan.py`, `docs/ideas/IDEA-20261102-standing-improvements.md` (рядок 522) і новий `docs/changes/2026-12-03-contract-risk-notverified-hint.md`.

## Що перевірено самостійно
- `make lint`: чисто.
- `uv run pytest -q tests/test_contract_risk_etherscan.py tests/test_contract_risk.py tests/test_server.py`: 127 passed.
- Логіка й вердикти не змінились: у коді лише нова гілка `elif es["verified"] is False` з `b.warn(...)` і речення в описі; `cross_check_source`, `assess` і `cross_check` не чіпано. Попередження стоїть усередині `else` після `if es is None`, тож без відповіді Etherscan (нема ключа, збій) його нема; для нерозпізнаної відповіді (`verified is None`) — теж нема. Дублювання з рядком про розбіжність нема: то окремий текст, тест рахує саме підказку.
- Твердження «so open_source fails» правдиве: за правилом «гірший вердикт» явне `verified=False` від Etherscan завжди дає `fail` (тест перевіряє вердикт для обох значень GoPlus).
- Формулювання не робить закритий код безпечним: вердикт лишається `fail`, сказано «may still show», а не «is verified»; загальне попередження «pass is not proof of safety» на місці.
- Інваріанти CLAUDE.md: інструмент не кидає виняток (лише `warn`), мережа й аналітика не зачеплені, новий інструмент не додано, тож чекліст п. 5 не застосовний; запис у `docs/changes/` є. README і PARITY змінювати не треба.
- Тести: тест присутності впаде на старому коді (рядка `only Etherscan's own verification database` в origin/main немає); тест відсутності стереже, що підказка не з'являється у трьох «не False» випадках і без ключа.

## Зауваження (не блокують)
1. **Низька.** Останнє речення попередження («Check other verifiers by hand before rejecting the token…») підштовхує лише в один бік. Варто дописати другу половину, щоб у випадку «обидва кажуть закритий» не лишалось враження, що токен, імовірно, нормальний: напр. «…; if no verifier has the source, treat the code as closed». Виправлення: доповнити рядок у `onchain.py` і перевірку `"closed" in found[0]` у тесті.
2. **Низька.** Нове речення в описі інструмента тестом не стережеться (на відміну від попередження). Якщо в `tests/test_server.py` чи `tests/test_contract_risk_etherscan.py` є перевірка тексту опису `contract_risk`, додати туди підрядок `only Etherscan's own verification database`; якщо нема, не обов'язково.
