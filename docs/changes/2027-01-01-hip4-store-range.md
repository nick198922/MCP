# 2027-01-01 · HIP-4: криве числове поле більше не валить увесь знімок (пункт 662)

Пункт 662 [постійної картки](../ideas/IDEA-20261102-standing-improvements.md), зауваження 7 [рев'ю HIP-4 збору](../reviews/2026-12-31-hip4-collect.md).

- **`Store.insert_hip4_snapshot` сам перевіряє числові поля** (`src/tradedesk/store/db.py`, помічник `_sql_number`). Раніше діапазон перевірявся лише для `outcome`: ціле ≥ 2^63 (наприклад, `yes_time_ms`) давало `OverflowError` на всій партії, а `inf` / `nan` писалися в SQLite як `Infinity` / NULL. Тепер числове поле, яке SQLite не може зберегти як звичайне число (ціле поза знаковими 64 бітами, `bool`, `inf` / `nan`, значення іншого типу), записується як `NULL`, а рядок і решта партії зберігаються.
- Правила відкидання рядка ті самі: неправильний `outcome`, порожній `underlying`, `expiry_ms` або `target`. Якщо кривим виявилось `expiry_ms` чи `target` (колонки `NOT NULL`), після обнулення рядок відкидається за цим же правилом, а не валить партію. JSON-колонки (`yes_levels`, `no_levels`, `missing`) і текстові (`underlying`, `deribit_expiry`) не змінено.
- **Тест** `test_store_nulls_a_bad_numeric_field_and_keeps_the_batch` (`tests/test_hip4_collect.py`): партія з 6 рядків (величезні цілі, `inf` / `nan`, `bool` і не-числа, кривий `expiry_ms` і `target`) зберігає 4 рядки, криві поля в них `NULL`. На старому коді тест падав з `OverflowError`.
