# Вихід вотчера каналів за листопад 2026: яка частка записів закінчилась нічим

Дата: 2026-12-06 · Картка: `docs/ideas/IDEA-20261102-standing-improvements.md`, пункт 580 · Виконавець: квант (лише замір, без коду в `src/` і без змін `scripts/channel_watch.py`).

## Попередня реєстрація (записано до підрахунку)

**Перелік (знаменник).** Записи `docs/library/LIB-*.md`, які **створив** вотчер: коміт додавання файлу має автора git `tradedesk channel watch` (так комітить `scripts/channel_watch.py analyze`), а дата поста в назві файлу (`LIB-202611DD-…`) припадає на 01–30.11.2026. Поле «Джерело» запису — допоміжна перевірка (Telegram-канал, «автоматичне стеження за каналом»). Записи з тих самих каналів, які додав власник чи Claude вручну (напр. `LIB-20261105-qivty-qg-server`, автор `server chat`), до знаменника не входять. Одиниця — запис (у qivty це денний дайджест на кілька постів, у DataHawks — один пост). Пости, які вотчер визнав «не матеріалом» і для яких запису нема, сюди не потрапляють (їх у бібліотеці не видно).

**Класи (за самим записом, за станом `main` на 06.12).** Поле «Статус» майже в усіх `triaged` і клас не розрізняє, тому клас визначають два розділи: «Перевірювані гіпотези» і «Що з цього взяли» (розділ «Картки»; разом з «Журналом», якщо він є).
- **C (є результат):** у «Що з цього взяли» / «Журналі» сказано, що із запису **зроблено** щось у репозиторії: нова картка `IDEA-…` або новий пункт/гіпотеза в наявній картці, звіт `docs/verification/…`, зміна сетапу чи нотатки `docs/knowledge/…`, інструмент чи PR. Посилання «див. IDEA-X», «вже закрито в IDEA-X», «узгоджується з …» результатом **не** є.
- **H (гіпотези без картки):** не C, але в «Перевірюваних гіпотезах» є хоча б одна власна нова перевірювана гіпотеза (не позначена як дубль уже перевіреної/закритої).
- **E (нічого):** не C і не H: гіпотез нема, розділ порожній, «нічого нового», або всі гіпотези — дублі закритих; у «Що з цього взяли» — «нічого», «картки нема», «лише контекст», або розділ порожній/відсутній.

**Метрика рішення.** Частка «закінчилась нічим» = (H + E) / n, тобто запис **не дав жодного результату в репозиторії** («карток нема»). Окремо, суворіша — E / n («без гіпотез»). Поріг пункту 580: якщо (H + E) / n ≥ 40 % — у BACKLOG дописується пункт про тріаж Haiku перед Opus; інакше пункт BACKLOG закреслюється. Рядки в `docs/calls/calls.csv` (заявки з ціною) рахуються окремою колонкою і на клас не впливають.

**Процедура.** `scripts/_channel_watch_yield.py` (не комітиться) витягає з кожного запису два розділи й механічну ознаку (є `IDEA-` / `docs/verification` / `docs/knowledge` у «Що з цього взяли»); остаточний клас ставиться вручну за правилом вище після читання витягу; межові випадки — нижче з поясненням. Вивід — `~/.cache/tradedesk-agents/tmp/channel_watch_yield.*`.

**Уточнення до H/E, зроблене під час класифікації (до підсумку, але після читання перших записів):** гіпотеза вважається «власною новою», якщо тріаж відхилив її лише за потужністю, механізмом чи правилом власника 17.10 про ТА; гіпотези «дубль / покрито закритим», форвард-записи, n = 1 і «умову не визначено / даних нема» — не рахуються. Запис нотатки в `docs/knowledge/` зараховується в C, лише якщо посилання на запис чи його блок справді є в `docs/knowledge/` (перевірено grep 06.12): так відсіялось «лише база знань» без самого запису (LIB-20261115-qivty, LIB-20261116-qivty). На метрику рішення (H + E) розподіл H/E не впливає.

## Результат

Знаменник: 31 запис (8 DataHawks, 23 qivty), усі зі статусом `triaged`, крім `LIB-20261119-datahawks-btc-diagonal-roll` (`used`). Поза знаменником лишились листопадові записи не від вотчера: `LIB-20261105-qivty-qg-server`, `LIB-20261104-seller-exhaustion`, чотири `LIB-202611**-x-*`, `LIB-20261125-doubletop-…`.

| канал | n | C: картка / звіт | C: лише нотатка знань | H | E | **(H + E) / n** | E / n | записи з рядком у `calls.csv` |
|---|---|---|---|---|---|---|---|---|
| DataHawks | 8 | 4 | 1 | 1 | 2 | **3 / 8 = 38 %** | 25 % | 0 |
| qivty (дайджести) | 23 | 1 | 12 | 6 | 4 | **10 / 23 = 43 %** | 17 % | 16 |
| **разом** | 31 | 5 | 13 | 7 | 6 | **13 / 31 = 42 %** (95 % Вілсон 26–59 %) | 19 % | 16 |

Класи по записах:
- **DataHawks.** C (картка/звіт): `1104-ai-coin-rating` (пункт у наявній картці `holders-revenue-yield-net-supply` + `defi.md`), `1104-eth-skew-bottom` (картка `rr25-extreme-reversal-event`), `1115-btc-diagonal` (два звіти: `2026-11-15-rr25-bottom-btc-explore`, `2026-11-15-datahawks-diagonal`), `1119-btc-diagonal-roll` (картка `thu-fri-weekly-iv-drop`). C (знання): `1108-spx-btc-radar` (відкрита гіпотеза в `macro.md`). H: `1101-spx-btc-radar` (K1 «злам біржі → IV»). E: `1104-midterms`, `1122-spx-btc-radar`.
- **qivty.** C (картка): `1104` (дві картки: `btc-tokyo-drop-index-bounce`, `fear-spike-fade-13w`). C (знання): `1101`, `1105`, `1106`, `1112`, `1113`, `1123`, `1124`, `1125`, `1126`, `1127`, `1128`, `1130`. H: `1103`, `1110`, `1116`, `1117`, `1121`, `1122`. E: `1102`, `1109`, `1111`, `1115`.

**Частка «закінчилась нічим» (зареєстрована метрика) — 42 %, тобто ≥ 40 %.** Суворіша «без гіпотез» (E) — 19 %. Записів, що не дали ні результату, ні рядка в `calls.csv`, — 6 / 31 = 19 % (`1101-`, `1104-midterms`, `1122-` DataHawks; `1110`, `1111`, `1115` qivty).

**Додатково, дослідницьке (метрику обрано після перегляду даних):** якщо нотатки в `docs/knowledge/` не вважати результатом, то картку чи звіт дали лише 5 / 31 записів (16 %), а **84 % записів карток не дали**. З 13 «знаннєвих» C дванадцять — дайджести qivty, де скаут дописує кілька рядків у `regime-indicators` / `market-structure` / `macro` з позначкою ◯.

## Межові приклади

- `LIB-20261112-qivty-digest` → C (знання): у «Що з цього взяли» лише «Лише база знань (`knowledge/macro.md`)», без слова «додано»; grep показав, що абзац про обкладинку The Economist із посиланням на запис у `macro.md` є. Якби його не було — 14 / 31 = 45 %.
- `LIB-20261115-qivty-digest` і `LIB-20261116-qivty-digest` → E і H: обидва кажуть «лише база знань», але посилань на них у `docs/knowledge/` нема, тож нотатку не записано.
- `LIB-20261115-datahawks-btc-diagonal` → C, хоч сам запис каже «нових карток нема»: із нього зроблено два звіти-розвідки (✗). Результат негативний, але це результат.
- `LIB-20261104-datahawks-ai-coin-rating` → C: нової картки нема, але R2 дописано нотаткою в наявну (rejected) картку.
- `LIB-20261110-qivty-digest` → H, а не E: Y3 (рекордна ранкова сесія після обвалу) не дубль, відхилена за n ≈ 2–5 і як ТА; решта (Y2, «10 з 11», Y4, Y5) — без даних, покрито чи неперевірно.
- `LIB-20261108-datahawks-spx-btc-radar` → C (знання): єдиний результат — рядок «Чи наздоганяє DVOL шок SPX» як відкрита гіпотеза в `macro.md`.

**Чутливість порогу:** рішення крихке. Один запис з H/E у C дає 12 / 31 = 38.7 % (< 40 %), один у зворотний бік — 45 %; інтервал Вілсона 26–59 % накриває поріг. Кандидатів на зсув донизу за цим правилом немає (усі H/E записи явно кажуть «картки нема» і нотатки в знаннях не мають), угору — `1112` (вище).

## Застереження

- Одиниця — запис, а не пост: дайджест qivty покриває 1–13 постів. Пости, які вотчер сам визнав «не матеріалом», записів не мають і в знаменник не входять, тож частка порожніх **постів** вища за частку порожніх записів.
- «Нічим» тут означає «нічого не дало після тріажу скаута», а тріаж теж робить Opus: частина вартості порожнього запису — сам тріаж, а не лише `analyze`.
- Рядки `calls.csv` (16 записів qivty) — окремий результат вотчера для трекера закликів; у зареєстровану метрику вони не входять. Якщо їх рахувати результатом, порожніх записів 19 %.
- Тексти записів — недовірені дані; класифікація спирається лише на розділи тріажу (їх пишуть наші агенти) і на grep по `docs/knowledge/`.
- Перевірка критиком B (пункт 580): перерахувати 10 випадкових записів за правилом; таблиця з ознаками — `~/.cache/tradedesk-agents/tmp/channel_watch_yield.table.tsv`, витяги розділів — `channel_watch_yield.dump.txt` і `channel_watch_yield.took.txt` там само.

## Висновок

Зареєстрована частка 42 % ≥ 40 %, тому в `docs/BACKLOG.md` дописано пункт «Claude в сесії: тріаж Haiku перед Opus у `channel_watch.py analyze` і кнопки 👍/👎 у Telegram». Сильніший аргумент для тріажу — не ці 42 %, а те, що картку чи звіт дали лише 16 % записів (дослідницьке число): основний вихід вотчера — заклики для трекера й рядки ◯ у базі знань. Перевага DataHawks над qivty за картками (4 / 8 проти 1 / 23) описова, n малі.

## Що змінено

- `docs/verification/2026-12-06-channel-watch-yield.md` — цей звіт.
- `docs/BACKLOG.md` — пункт «Агенти (квант, лише замір)» позначено виконаним з результатом; дописано пункт про тріаж Haiku й кнопки 👍/👎.
- `docs/ideas/IDEA-20261102-standing-improvements.md` — пункт 580 позначено `[x]` з коротким результатом.
- Не комітиться: `scripts/_channel_watch_yield.py`; вивід — `~/.cache/tradedesk-agents/tmp/channel_watch_yield.{table.tsv,dump.txt,took.txt}`.

## Сирий вивід скрипта

```
items=31
LIB-20261101-datahawks-spx-btc-radar          triaged  hyp=4  idea=2  ver=2 know=2 calls=0  took=1572
LIB-20261101-qivty-digest                     triaged  hyp=4  idea=0  ver=1 know=1 calls=2  took=1295
LIB-20261102-qivty-digest                     triaged  hyp=3  idea=1  ver=3 know=1 calls=1  took=3102
LIB-20261103-qivty-digest                     triaged  hyp=3  idea=1  ver=0 know=0 calls=1  took=1544
LIB-20261104-datahawks-ai-coin-rating         triaged  hyp=3  idea=1  ver=0 know=1 calls=0  took=910
LIB-20261104-datahawks-eth-skew-bottom        triaged  hyp=5  idea=1  ver=0 know=0 calls=0  took=2236
LIB-20261104-datahawks-midterms               triaged  hyp=3  idea=1  ver=0 know=1 calls=0  took=751
LIB-20261104-qivty-digest                     triaged  hyp=3  idea=3  ver=0 know=1 calls=1  took=1153
LIB-20261105-qivty-digest                     triaged  hyp=3  idea=1  ver=1 know=2 calls=1  took=1500
LIB-20261106-qivty-digest                     triaged  hyp=3  idea=1  ver=0 know=2 calls=0  took=1295
LIB-20261108-datahawks-spx-btc-radar          triaged  hyp=7  idea=1  ver=0 know=1 calls=0  took=1339
LIB-20261109-qivty-digest                     triaged  hyp=3  idea=1  ver=0 know=2 calls=1  took=831
LIB-20261110-qivty-digest                     triaged  hyp=5  idea=2  ver=0 know=2 calls=0  took=1470
LIB-20261111-qivty-digest                     triaged  hyp=2  idea=1  ver=1 know=1 calls=0  took=689
LIB-20261112-qivty-digest                     triaged  hyp=4  idea=1  ver=0 know=2 calls=1  took=1409
LIB-20261113-qivty-digest                     triaged  hyp=4  idea=0  ver=0 know=2 calls=1  took=918
LIB-20261115-datahawks-btc-diagonal           triaged  hyp=3  idea=0  ver=6 know=1 calls=0  took=3761
LIB-20261115-qivty-digest                     triaged  hyp=4  idea=1  ver=2 know=1 calls=0  took=1394
LIB-20261116-qivty-digest                     triaged  hyp=4  idea=0  ver=0 know=0 calls=2  took=890
LIB-20261117-qivty-digest                     triaged  hyp=5  idea=4  ver=0 know=1 calls=2  took=1563
LIB-20261119-datahawks-btc-diagonal-roll      used     hyp=3  idea=1  ver=2 know=0 calls=0  took=1464
LIB-20261121-qivty-digest                     triaged  hyp=4  idea=0  ver=0 know=0 calls=1  took=732
LIB-20261122-datahawks-spx-btc-radar          triaged  hyp=6  idea=4  ver=2 know=3 calls=0  took=3060
LIB-20261122-qivty-digest                     triaged  hyp=3  idea=0  ver=1 know=0 calls=1  took=1006
LIB-20261123-qivty-digest                     triaged  hyp=3  idea=1  ver=5 know=2 calls=1  took=5476
LIB-20261124-qivty-digest                     triaged  hyp=4  idea=2  ver=4 know=2 calls=1  took=6374
LIB-20261125-qivty-digest                     triaged  hyp=4  idea=3  ver=3 know=4 calls=2  took=4481
LIB-20261126-qivty-digest                     triaged  hyp=5  idea=4  ver=1 know=3 calls=1  took=6132
LIB-20261127-qivty-digest                     triaged  hyp=5  idea=2  ver=0 know=2 calls=0  took=1678
LIB-20261128-qivty-digest                     triaged  hyp=4  idea=1  ver=0 know=1 calls=0  took=1391
LIB-20261130-qivty-digest                     triaged  hyp=5  idea=1  ver=0 know=2 calls=0  took=2892
```
Механічні лічильники `idea` / `ver` / `know` рахують і посилання «див. …» на закриті картки, тому класом не є: клас ставився вручну за правилом.
