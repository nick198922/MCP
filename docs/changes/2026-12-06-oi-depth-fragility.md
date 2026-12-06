# 2026-12-06 — oi-depth-fragility: прогін за реєстрацією

- Квант: повний прогін картки `IDEA-20261206-oi-depth-fragility` без відхилень від реєстрації → ✗ `rejected` (остаточно після рев'ю критика B, правки лише формулювань): глибина книги ±1 % понад OI / обіг і HAR додає до діапазону наступної доби +0.011 ln-пункта [+0.001; +0.022] < порогу 0.02, позитив лише у 2023, з 2024-10 ≈ 0. Звіт `docs/verification/2026-12-06-oi-depth-fragility.md`.
- Розвідувально, без власної реєстрації: OI / обіг дає +0.095 [+0.083; +0.107], але нестабільно (IS +0.075 → OOS +0.155) і не відокремлено від повернення обігу до середнього, віку лістингу й типу монети — кандидат на окрему картку з цими контролями.
- `scripts/verify_oi_depth_fragility.py`: стадія `report` (моделі A / B, CI, ворота, плацебо, стійкість, 5a, H2, H3 з DVOL, узгодження OI з API) і `fetch --reverse` для другого процесу.
- `analytics/oi_depth_fragility.py`: `group_sides`, `circular_block_indices`, `mean_ci_wider`, `expanding_top_flag`, групи в `quintile_spread`, цілі `r1` і `rv3` у `day_features`; тести в `tests/test_oi_depth_fragility.py`.
- База знань: рядок «Ліквідність книги заявок» у `docs/knowledge/README.md`.
