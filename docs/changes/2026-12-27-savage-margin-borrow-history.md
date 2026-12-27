# 2026-12-27 — Savage марж-шорти п. 2: реєстрація тесту ставки позики (квант)

- Картка `docs/ideas/IDEA-20261227-savage-margin-shorts.md`: «Попередня реєстрація п. 2». Порівнюємо ставку позики Binance (CoinGlass, щоденна) у дні його марж-шортів з контролями того самого дня: той самий квінтиль обороту, найближча зміна ціни дня D − 1. Метрика — matched-set AUC за трьома ознаками (рівень, зміна за 1 і 7 днів). Ворота як у п. 4 основної картки, з Бонферроні на 3 ознаки й MDE-воротами.
- Нова чиста аналітика `src/tradedesk/analytics/savage_margin_borrow.py` з тестами на синтетичних еталонах `tests/test_savage_margin_borrow.py`. Перевіряються, зокрема, AUC = Φ(d/√2) і незалежність ознак від рядів дня події й пізніших.
- Ранер `scripts/verify_savage_margin_borrow_history.py` (тест `tests/test_verify_savage_margin_borrow_history.py`). Режим `--smoke` друкує лише підрахунки, `--run` — повний прогін наступним кроком. 1d бари UM кешуються в `~/.cache/tradedesk-agents/savage_margin_borrow_history/k1d/`.
- Метрик ще не рахували. Приватні файли CoinGlass у git не потрапляють.
