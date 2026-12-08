# 08.12 — @DataHawks: завантаження й розбори вимкнено

- Рішення власника 08.12. `scripts/channel_watch.py`: канал має позначку `off` у `WATCHED`, тож `run` / `poll` / `analyze` / `status` без `--channel` його не чіпають. @qivty працює, як раніше.
- Збережені пости, записи `LIB-…-datahawks-…` і картки з них лишаються; `show --channel DataHawks` читає архів.
- Увімкнути назад: прибрати `off`.
