# 2026-12-04 · Попередження `dex_pairs` про `null` і тест на застереження `liquidations_history` (пункт 530)

- **`dex_pairs`** (`src/tradedesk/tools/onchain.py`): загальне попередження про евристику `likely_fake` тепер каже «null where the chain has no canonical list», щоб правило про «non-canonical address» не читалося як вирок на мережах без списку канонічних адрес ([рев'ю](../reviews/2026-12-04-dex-pairs-unlisted-chain.md), зауваження 3). Логіка, пороги й адреси ті самі.
- **Тести:** `tests/test_onchain.py` перевіряє нове півречення в загальному попередженні; `tests/test_coinalyze_exchanges.py::test_descriptions_state_usd_conversion_and_exchanges` стереже «measured on BTC and ETH only» в описі `liquidations_history` ([рев'ю](../reviews/2026-12-04-liq-step-scope.md), зауваження 1).
