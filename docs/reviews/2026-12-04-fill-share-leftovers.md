# Рев'ю C: пункт 547, частка заповнення (докстрінг, README, тести)

**Вердикт: approve.**

Обсяг: незакомічений diff (`README.md`, докстрінг у `src/tradedesk/analytics/checkpoint.py`, `tests/test_checkpoint_report.py`, `docs/changes/2026-12-04-fill-share-leftovers.md`; у картці лише додано сам пункт 547).

## Перевірено самостійно
- `make lint`: чисто.
- `uv run pytest -q tests/test_checkpoint_report.py tests/test_demo_status.py`: 143 passed. Повний набір не запускався.
- Код обчислення, смуги, вердикти й `execution/` не змінені: у `checkpoint.py` змінено лише докстрінг.
- `unknown` не входить ні в `done`, ні в `ahead`, ні в `stale` (`fill_forward`). `_resolve_unknown` (`execution/demo_trader.py`) переводить його в `pending` або `rejected`, або лишає `unknown`. Докстрінг відповідає коду.
- `rest_until == now`: `past` використовує `<=`, `ahead` використовує `>`. Строк уже минув, як і написано.
- README: `_setup_rows` у `tools/demo_status.py` додає `fill.notes` незалежно від `include_details`; обрізання за 600 символів стосується лише `block["notes"]`. `tests/test_demo_status.py` (рядок 116) це закріплює.
- Тести: рядок `closing` змінює примітку з 8/5 на 9/6, тож тест упаде, якщо `closing` випаде з `FILLED_STATUSES` у `ahead` чи `filled_now`.
- Мутацію `<=` на `<` я не запускав (код не редагую), перевірив читанням: обидва рядки з `rest_until == NOW` випали б з `done`, n = 0 замість 2, тест упав би.

## Знахідки
1. (не блокує) Докстрінг каже «the note may count one placement fewer». Якщо `unknown` одночасно кілька, примітка покаже менше на їхню кількість. Те саме формулювання «на 1 меншим» у `docs/changes/`. Виправляти за нагоди: «one fewer per such row».

Блокерів нема.
