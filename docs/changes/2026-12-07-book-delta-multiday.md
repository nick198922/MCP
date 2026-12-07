# 2026-12-07 — book-delta-multiday: дельта стакана BTC як напрям на 2–4 доби

- Квант: картка `IDEA-20261207-book-delta-multiday` (правило з поста Savage Traderrr) → ✗ `rejected`, критик B: approve, лише для перпа Binance ±1 % на денних середніх: верхня проти нижньої третини сигналу за 3 доби +0.13 % [−0.62; +0.86] < 1.0 %, n 1 266, OOS +0.40 % [−1.02; +1.75], плацебо p 0.39. Агрегований спот не перевірено. Звіт `docs/verification/2026-12-07-book-delta-multiday.md`.
- `scripts/verify_book_delta_multiday.py` (стадії `fetch`, `quality`, `report`, `explore`; `report --synthetic` перевіряє код на випадкових цінах) і `src/tradedesk/analytics/book_delta.py` з тестами `tests/test_book_delta.py`.
- База знань: рядок «Ліквідність книги заявок» у `docs/knowledge/README.md`; у `docs/knowledge/data-sources.md` — пастка `bookDepth` (серії діб з майже порожнім одним боком).
