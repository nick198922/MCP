# 2026-12-27: verify_liq_map_calibration, тест stage_fetch і expect_404

- `scripts/verify_liq_map_calibration.py`, `stage_fetch`: для днів молодших за 3 доби обидва запити (метрики й свічки 1m) йдуть з `expect_404=True`, тож очікуваний 404 ще не опублікованого дня не потрапляє в health провайдера як збій. Раніше це було лише в логіці маркера `missing`; провайдер не змінено.
- Тести в `tests/test_verify_liq_map_calibration.py` з фейковим `rt` без мережі: свічки пишуться з 5 полів, 404 старого дня пише маркер `missing`, 404 свіжого дня маркера не пише, прапорець `expect_404` залежить від віку дня.
- BACKLOG: п. 1–2 рядка `verify_liq_map_calibration.py` закрито, п. 3 (лаг кожного файлу перед іншими `verify_*`) лишається.
