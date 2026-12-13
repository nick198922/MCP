# 2026-12-13: S14 звірка демо, однакова фільтрація NaN (пункт 615)

- Код уже виправлений раніше: `has_r`, `fin_stat` і `bar_ci` у `scripts/verify_s38_demo_vs_passport.py` відкидають нескінченні й `NaN` через `math.isfinite`, як і `finite_rows`; `v12.stat` не змінювався (файл зареєстрований).
- Додано тест `test_s14_branch_nan_r_is_dropped_everywhere_so_n_agree`: `r_demo = NaN` не потрапляє ні в основний рядок, ні в рядок «1d», ні в поріг A.4, ні в підрахунок шортів; n збігаються.
- Позитивний тест застереження вже є: `test_s14_branch_caveat_and_flag_when_the_excess_sits_on_the_1d_branch`.
