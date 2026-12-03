### contract_risk: тест на застереження «not verified» в описі (пункт 524)

- Новий тест `test_description_states_not_verified_scope` у `tests/test_contract_risk_etherscan.py` перевіряє, що в описі `contract_risk` є речення «only Etherscan's own verification database» і порада перевірити інших верифікаторів вручну.
- Друга половина попередження («if no verifier has the source, treat the code as closed») уже є в main (коміт 522), і тест попередження її вже перевіряє, тож `src/tradedesk/tools/onchain.py` не змінено; вердикти й логіка ті самі.
