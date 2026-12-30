# Savage п. 15 — агрегований спот CoinGlass на історії (4h, 1d, дивергенція)

**Вердикт: ◯ для всіх трьох тестів — ворота потужності не пройдено, результат лише описовий.** Це не «ефекту немає» і не знахідка.

| Тест (BTC) | оцінка | CI | MDE₈₀ / практичний розмір | Holm | вердикт |
|---|---|---|---|---|---|
| (а) 4h, дельта 12 барів → 18 барів | −1.55 % | [−3.97; +0.37] | 3.30 % / 1.0 % | 1.000 | ◯ |
| (а′) 1d, правила IDEA-20261207 | +0.74 % | [−0.06; +1.55] | 1.21 % / 1.0 % | 0.107 | ◯ |
| (б) дивергенція ціна/дельта, k=2 h=3 | −0.04 % (net угод −0.45 %) | [−0.26; +0.19] | 0.34 % / 0.30 % | 1.000 | ◯ |

**Як читати (критик B, `docs/reviews/2026-12-30-savage-p15-agg-spot.md`):**
- (а): знак протилежний гіпотезі, майже весь у вибірці IS (≈ 7 тижнів); OOS +0.03 %. Це шум при MDE 3.3 %, не «дельта працює навпаки».
- (а′): сира p 0.036, але Holm 0.107 і плацебо 0.079; на ETH ефекту немає. Не знахідка. Історію 1d вичерпано: далі лише нові дані (п. 16 живі файли, п. 17 власний агрегат) під новою реєстрацією або як форвард-контекст; сітку не розширювати.
- (б): угоди BTC програють витрати вже до комісій (gross −0.34 %); плацебо p 0.091 не означає, що угоди заробляють. Одна клітинка сітки з CI нижче нуля (k3/h1) — 1 з 18, випадок. ETH (б) програє (−0.45 %, CI нижче нуля), але реверс сигналу без нової реєстрації не пропонується.

**Застереження:**
- 4h CoinGlass — лише ≈ 180 днів (2026-06-11 … 12-08), один режим ринку; один знімок на бар, тож внутрішньоденну версію автора це не відтворює.
- Добова серія — знімок ≈ 00:00 UTC того ж дня, не добове середнє, як у IDEA-20261207; вхід — на відкритті наступної доби (без lookahead, перевірено критиком).
- Рядки перекриваються: ефективна вибірка ≈ 40 вікон для (а) і ≈ 280 для (а′).
- Витрати й funding — Bybit perp, ціни — Binance спот.
- Реєстрація зафіксована комітом `0db01bfc` до прогону; відхилень немає.

Нижче — сирий вивід `scripts/verify_savage_p15_agg_spot.py run` (англійською, без змін).

---

Savage item 15 run, 2026-12-30T17:06:57+00:00; commit 018ac2f265bcf6f36c43d946dff5baf266c2c50f; allow_dirty False; uncommitted guarded paths 0

================ BTC (PRIMARY)

(a) 4h: top minus bottom third of the 12-bar delta sum, next 18 bars, control R_12: rows 708, signal 2026-08-12 12:00 .. 2026-12-08 08:00; IS 278, OOS 411
  full sample                                  n   708  Δ -1.55 %  CI [-3.97 %; +0.37 %]  SE 1.11 %  MDE80 3.30 %
  IS (exit before 2026-10-01)                  n   278  Δ -1.10 %  CI [-5.17 %; +1.31 %]  SE 1.64 %  MDE80 4.86 %
  OOS (signal from 2026-10-01)                 n   411  Δ +0.03 %  CI [-1.94 %; +1.71 %]  SE 0.95 %  MDE80 2.81 %
  placebo 999 shifts >= 180 bars: mean +0.26 %, SD 1.63 %, 95th +2.75 %, p 0.880
  no control                                   n   708  Δ -1.70 %  CI [-4.18 %; +0.60 %]  SE 1.24 %  MDE80 3.68 %
  mean control return by third (bottom/middle/top): +2.33 % / -0.20 % / -2.61 %
  grid L x H (all cells):
  L=6 H=12                                     n   714  Δ -0.92 %  CI [-2.85 %; +1.01 %]  SE 0.99 %  MDE80 2.95 %
  L=6 H=18                                     n   714  Δ -0.89 %  CI [-3.20 %; +1.14 %]  SE 1.11 %  MDE80 3.30 %
  L=6 H=24                                     n   714  Δ -1.50 %  CI [-4.10 %; +0.80 %]  SE 1.25 %  MDE80 3.70 %
  L=12 H=12                                    n   708  Δ -0.81 %  CI [-2.78 %; +0.65 %]  SE 0.88 %  MDE80 2.62 %
  L=12 H=18                                    n   708  Δ -1.55 %  CI [-3.97 %; +0.37 %]  SE 1.11 %  MDE80 3.30 %
  L=12 H=24                                    n   708  Δ -1.07 %  CI [-3.87 %; +1.24 %]  SE 1.30 %  MDE80 3.87 %
  L=18 H=12                                    n   702  Δ -1.71 %  CI [-4.58 %; +0.27 %]  SE 1.25 %  MDE80 3.72 %
  L=18 H=18                                    n   702  Δ -1.69 %  CI [-5.49 %; +1.01 %]  SE 1.68 %  MDE80 4.98 %
  L=18 H=24                                    n   702  Δ -1.43 %  CI [-5.69 %; +2.82 %]  SE 2.17 %  MDE80 6.45 %
  imbalance instead of the USD delta           n   708  Δ -0.86 %  CI [-3.00 %; +1.19 %]  SE 1.07 %  MDE80 3.17 %
  range +-0.5 %                                n   708  Δ -1.55 %  CI [-4.86 %; +0.90 %]  SE 1.48 %  MDE80 4.40 %
  range +-2 %                                  n   708  Δ -1.74 %  CI [-3.80 %; +0.32 %]  SE 1.05 %  MDE80 3.12 %
  tercile window 1000000 (min 180)             n   888  Δ -0.84 %  CI [-2.83 %; +0.70 %]  SE 0.89 %  MDE80 2.64 %
  costs, long top / short bottom per row: net -0.89 % CI [-1.86 %; +0.07 %]; +slippage -0.99 % (notional)

(a') 1d: top minus bottom third of the 2-day delta sum, next 3 days, control R2: rows 836, signal 2024-08-24 00:00 .. 2026-12-07 00:00; IS 399, OOS 433
  full sample                                  n   836  Δ +0.74 %  CI [-0.06 %; +1.55 %]  SE 0.41 %  MDE80 1.21 %
  IS (exit before 2025-10-01)                  n   399  Δ +0.74 %  CI [-0.40 %; +1.89 %]  SE 0.59 %  MDE80 1.74 %
  OOS (signal from 2025-10-01)                 n   433  Δ +0.85 %  CI [-0.32 %; +2.05 %]  SE 0.60 %  MDE80 1.78 %
  placebo 999 shifts >= 30 bars: mean +0.03 %, SD 0.48 %, 95th +0.81 %, p 0.079
  no control                                   n   836  Δ +0.76 %  CI [-0.05 %; +1.56 %]  SE 0.41 %  MDE80 1.22 %
  mean control return by third (bottom/middle/top): +0.94 % / -0.21 % / -0.85 %
  grid L x H (all cells):
  L=1 H=2                                      n   837  Δ +0.14 %  CI [-0.39 %; +0.71 %]  SE 0.28 %  MDE80 0.84 %
  L=1 H=3                                      n   837  Δ +0.62 %  CI [-0.08 %; +1.35 %]  SE 0.36 %  MDE80 1.08 %
  L=1 H=4                                      n   837  Δ +0.76 %  CI [+0.00 %; +1.55 %]  SE 0.39 %  MDE80 1.17 %
  L=2 H=2                                      n   836  Δ +0.45 %  CI [-0.14 %; +1.06 %]  SE 0.30 %  MDE80 0.90 %
  L=2 H=3                                      n   836  Δ +0.74 %  CI [-0.06 %; +1.55 %]  SE 0.41 %  MDE80 1.21 %
  L=2 H=4                                      n   836  Δ +0.92 %  CI [-0.04 %; +1.88 %]  SE 0.49 %  MDE80 1.46 %
  L=3 H=2                                      n   835  Δ +0.37 %  CI [-0.31 %; +1.06 %]  SE 0.35 %  MDE80 1.03 %
  L=3 H=3                                      n   835  Δ +0.67 %  CI [-0.27 %; +1.62 %]  SE 0.48 %  MDE80 1.43 %
  L=3 H=4                                      n   835  Δ +0.50 %  CI [-0.66 %; +1.65 %]  SE 0.59 %  MDE80 1.75 %
  imbalance instead of the USD delta           n   836  Δ +0.74 %  CI [-0.05 %; +1.56 %]  SE 0.41 %  MDE80 1.21 %
  range +-0.5 %                                n   702  Δ +0.59 %  CI [-0.27 %; +1.45 %]  SE 0.44 %  MDE80 1.30 %
  range +-2 %                                  n   774  Δ +0.13 %  CI [-0.71 %; +0.97 %]  SE 0.42 %  MDE80 1.26 %
  tercile window 90 (min 60)                   n   896  Δ +0.48 %  CI [-0.28 %; +1.25 %]  SE 0.39 %  MDE80 1.16 %
  tercile window 365 (min 240)                 n   716  Δ +0.92 %  CI [+0.03 %; +1.82 %]  SE 0.46 %  MDE80 1.36 %
  costs, long top / short bottom per row: net +0.27 % CI [-0.13 %; +0.67 %]; +slippage +0.17 % (notional)
  phase t mod 3 = 0                            n   278  Δ +0.76 %  CI [-0.60 %; +2.11 %]  SE 0.70 %  MDE80 2.08 %
  phase t mod 3 = 1                            n   279  Δ +0.88 %  CI [-0.24 %; +2.06 %]  SE 0.59 %  MDE80 1.75 %
  phase t mod 3 = 2                            n   279  Δ +0.57 %  CI [-0.59 %; +1.82 %]  SE 0.61 %  MDE80 1.82 %
  year 2024                                    n   130  Δ +1.26 %  CI [-1.20 %; +3.72 %]  SE 1.26 %  MDE80 3.74 %
  year 2025                                    n   365  Δ +0.51 %  CI [-0.71 %; +1.82 %]  SE 0.64 %  MDE80 1.89 %
  year 2026                                    n   341  Δ +0.91 %  CI [-0.25 %; +2.15 %]  SE 0.60 %  MDE80 1.80 %

(b) 4h divergence k=2 h=3 (cross), non-overlapping trades, net of 2 x 0.055 % and Bybit funding
  primary                                      n  178 (short 90)  net -0.04 %  CI [-0.26 %; +0.19 %]  gross +0.07 %  MDE80 0.34 %
  IS n 105 mean net -0.02 %; OOS n 73 mean net -0.07 %
  placebo 999 shifts >= 180 bars: mean -0.20 %, 95th -0.01 %, p 0.091
  grid k x h (cross), all cells:
  k=1 h=1                                      n  185 (short 89)  net -0.03 %  CI [-0.17 %; +0.09 %]  gross +0.08 %  MDE80 0.19 %
  k=1 h=2                                      n  166 (short 83)  net +0.09 %  CI [-0.10 %; +0.28 %]  gross +0.20 %  MDE80 0.29 %
  k=1 h=3                                      n  143 (short 67)  net +0.04 %  CI [-0.19 %; +0.28 %]  gross +0.15 %  MDE80 0.36 %
  k=1 h=4                                      n  131 (short 59)  net +0.04 %  CI [-0.25 %; +0.35 %]  gross +0.15 %  MDE80 0.46 %
  k=1 h=5                                      n  111 (short 49)  net +0.05 %  CI [-0.30 %; +0.46 %]  gross +0.16 %  MDE80 0.58 %
  k=1 h=6                                      n  100 (short 46)  net +0.01 %  CI [-0.50 %; +0.54 %]  gross +0.12 %  MDE80 0.77 %
  k=2 h=1                                      n  288 (short 143)  net -0.07 %  CI [-0.20 %; +0.06 %]  gross +0.04 %  MDE80 0.20 %
  k=2 h=2                                      n  218 (short 110)  net -0.01 %  CI [-0.18 %; +0.17 %]  gross +0.10 %  MDE80 0.26 %
  k=2 h=3                                      n  178 (short 90)  net -0.04 %  CI [-0.26 %; +0.19 %]  gross +0.07 %  MDE80 0.34 %
  k=2 h=4                                      n  148 (short 69)  net -0.03 %  CI [-0.31 %; +0.25 %]  gross +0.08 %  MDE80 0.42 %
  k=2 h=5                                      n  132 (short 60)  net -0.01 %  CI [-0.33 %; +0.32 %]  gross +0.10 %  MDE80 0.49 %
  k=2 h=6                                      n  115 (short 53)  net +0.08 %  CI [-0.52 %; +0.68 %]  gross +0.19 %  MDE80 0.90 %
  k=3 h=1                                      n  305 (short 144)  net -0.13 %  CI [-0.24 %; -0.02 %]  gross -0.02 %  MDE80 0.17 %
  k=3 h=2                                      n  234 (short 111)  net -0.11 %  CI [-0.30 %; +0.07 %]  gross -0.00 %  MDE80 0.28 %
  k=3 h=3                                      n  183 (short 85)  net -0.19 %  CI [-0.43 %; +0.05 %]  gross -0.08 %  MDE80 0.37 %
  k=3 h=4                                      n  152 (short 70)  net -0.16 %  CI [-0.57 %; +0.16 %]  gross -0.05 %  MDE80 0.57 %
  k=3 h=5                                      n  135 (short 64)  net -0.16 %  CI [-0.63 %; +0.20 %]  gross -0.05 %  MDE80 0.64 %
  k=3 h=6                                      n  123 (short 56)  net -0.27 %  CI [-0.73 %; +0.18 %]  gross -0.16 %  MDE80 0.69 %
  mode falls (delta < 0 and below its value k bars ago) n  260 (short 143)  net -0.12 %  CI [-0.36 %; +0.12 %]  gross -0.01 %  MDE80 0.36 %
  range +-0.5 %                                n  179 (short 91)  net -0.03 %  CI [-0.26 %; +0.20 %]  gross +0.08 %  MDE80 0.34 %
  range +-2 %                                  n  140 (short 77)  net -0.11 %  CI [-0.39 %; +0.16 %]  gross -0.00 %  MDE80 0.42 %
  entry one bar later                          n  178 (short 90)  net -0.18 %  CI [-0.39 %; +0.02 %]  gross -0.07 %  MDE80 0.31 %
  slippage stress +0.05 %/side                 n  178 (short 90)  net -0.14 %  CI [-0.36 %; +0.09 %]  gross +0.07 %  MDE80 0.34 %
  shorts only                                  n   90 (short 90)  net +0.15 %  CI [-0.26 %; +0.57 %]  gross +0.26 %  MDE80 0.63 %
  longs only                                   n   88 (short 0)  net -0.23 %  CI [-0.67 %; +0.15 %]  gross -0.12 %  MDE80 0.61 %
  without the 5 best trades (fragility only)   n  173 (short 88)  net -0.23 %  CI [-0.50 %; +0.04 %]  gross -0.12 %  MDE80 0.41 %

================ ETH (descriptive transfer, no verdict)

(a) 4h: top minus bottom third of the 12-bar delta sum, next 18 bars, control R_12: rows 708, signal 2026-08-12 12:00 .. 2026-12-08 08:00; IS 278, OOS 411
  full sample                                  n   708  Δ -2.36 %  CI [-6.60 %; +1.27 %]  SE 1.94 %  MDE80 5.77 %
  IS (exit before 2026-10-01)                  n   278  Δ -1.31 %  CI [-6.98 %; +1.68 %]  SE 2.18 %  MDE80 6.48 %
  OOS (signal from 2026-10-01)                 n   411  Δ +4.73 %  CI [-1.29 %; +11.99 %]  SE 3.37 %  MDE80 9.99 %
  placebo 999 shifts >= 180 bars: mean +0.79 %, SD 2.24 %, 95th +4.44 %, p 0.888
  no control                                   n   708  Δ -2.43 %  CI [-6.57 %; +1.68 %]  SE 2.09 %  MDE80 6.21 %
  mean control return by third (bottom/middle/top): +2.42 % / -0.94 % / -2.01 %
  grid L x H (all cells):
  L=6 H=12                                     n   714  Δ -1.34 %  CI [-3.60 %; +1.27 %]  SE 1.21 %  MDE80 3.61 %
  L=6 H=18                                     n   714  Δ -1.87 %  CI [-5.01 %; +1.48 %]  SE 1.63 %  MDE80 4.83 %
  L=6 H=24                                     n   714  Δ -2.68 %  CI [-6.65 %; +1.43 %]  SE 2.02 %  MDE80 6.01 %
  L=12 H=12                                    n   708  Δ -1.99 %  CI [-5.31 %; +0.86 %]  SE 1.53 %  MDE80 4.54 %
  L=12 H=18                                    n   708  Δ -2.36 %  CI [-6.60 %; +1.27 %]  SE 1.94 %  MDE80 5.77 %
  L=12 H=24                                    n   708  Δ -2.74 %  CI [-7.09 %; +0.75 %]  SE 1.98 %  MDE80 5.89 %
  L=18 H=12                                    n   702  Δ -1.51 %  CI [-5.61 %; +1.50 %]  SE 1.80 %  MDE80 5.35 %
  L=18 H=18                                    n   702  Δ -1.82 %  CI [-6.48 %; +1.19 %]  SE 1.99 %  MDE80 5.90 %
  L=18 H=24                                    n   702  Δ -2.06 %  CI [-6.96 %; +1.39 %]  SE 2.12 %  MDE80 6.30 %
  imbalance instead of the USD delta           n   708  Δ -1.74 %  CI [-5.87 %; +2.22 %]  SE 1.98 %  MDE80 5.87 %
  range +-0.5 %                                n   708  Δ +1.52 %  CI [-1.75 %; +5.81 %]  SE 1.96 %  MDE80 5.83 %
  range +-2 %                                  n   708  Δ -2.74 %  CI [-5.08 %; -0.90 %]  SE 1.07 %  MDE80 3.16 %
  tercile window 1000000 (min 180)             n   888  Δ -0.39 %  CI [-2.75 %; +1.55 %]  SE 1.08 %  MDE80 3.22 %
  costs, long top / short bottom per row: net -1.32 % CI [-3.06 %; +0.41 %]; +slippage -1.42 % (notional)

(a') 1d: top minus bottom third of the 2-day delta sum, next 3 days, control R2: rows 836, signal 2024-08-24 00:00 .. 2026-12-07 00:00; IS 399, OOS 433
  full sample                                  n   836  Δ -0.28 %  CI [-1.46 %; +0.91 %]  SE 0.60 %  MDE80 1.80 %
  IS (exit before 2025-10-01)                  n   399  Δ -0.90 %  CI [-2.97 %; +1.13 %]  SE 1.04 %  MDE80 3.09 %
  OOS (signal from 2025-10-01)                 n   433  Δ +0.46 %  CI [-0.67 %; +1.65 %]  SE 0.60 %  MDE80 1.78 %
  placebo 999 shifts >= 30 bars: mean +0.07 %, SD 0.80 %, 95th +1.43 %, p 0.656
  no control                                   n   836  Δ -0.23 %  CI [-1.43 %; +0.98 %]  SE 0.62 %  MDE80 1.83 %
  mean control return by third (bottom/middle/top): +1.18 % / -0.57 % / -0.82 %
  grid L x H (all cells):
  L=1 H=2                                      n   837  Δ -0.47 %  CI [-1.43 %; +0.48 %]  SE 0.49 %  MDE80 1.44 %
  L=1 H=3                                      n   837  Δ -0.03 %  CI [-1.14 %; +1.09 %]  SE 0.57 %  MDE80 1.69 %
  L=1 H=4                                      n   837  Δ -0.30 %  CI [-1.61 %; +1.00 %]  SE 0.67 %  MDE80 1.98 %
  L=2 H=2                                      n   836  Δ -0.24 %  CI [-1.18 %; +0.70 %]  SE 0.48 %  MDE80 1.43 %
  L=2 H=3                                      n   836  Δ -0.28 %  CI [-1.46 %; +0.91 %]  SE 0.60 %  MDE80 1.80 %
  L=2 H=4                                      n   836  Δ -0.30 %  CI [-1.72 %; +1.12 %]  SE 0.73 %  MDE80 2.15 %
  L=3 H=2                                      n   835  Δ -0.29 %  CI [-1.22 %; +0.63 %]  SE 0.47 %  MDE80 1.40 %
  L=3 H=3                                      n   835  Δ -0.09 %  CI [-1.31 %; +1.12 %]  SE 0.62 %  MDE80 1.84 %
  L=3 H=4                                      n   835  Δ -0.37 %  CI [-1.85 %; +1.11 %]  SE 0.75 %  MDE80 2.24 %
  imbalance instead of the USD delta           n   836  Δ -0.35 %  CI [-1.58 %; +0.87 %]  SE 0.63 %  MDE80 1.86 %
  range +-0.5 %                                n   702  Δ -0.51 %  CI [-1.95 %; +0.95 %]  SE 0.74 %  MDE80 2.20 %
  range +-2 %                                  n   774  Δ +0.96 %  CI [-0.51 %; +2.42 %]  SE 0.75 %  MDE80 2.22 %
  tercile window 90 (min 60)                   n   896  Δ -0.67 %  CI [-1.78 %; +0.43 %]  SE 0.56 %  MDE80 1.68 %
  tercile window 365 (min 240)                 n   716  Δ +0.05 %  CI [-1.30 %; +1.37 %]  SE 0.68 %  MDE80 2.02 %
  costs, long top / short bottom per row: net -0.20 % CI [-0.84 %; +0.38 %]; +slippage -0.30 % (notional)
  phase t mod 3 = 0                            n   278  Δ -0.53 %  CI [-2.08 %; +1.07 %]  SE 0.81 %  MDE80 2.41 %
  phase t mod 3 = 1                            n   279  Δ -0.18 %  CI [-1.79 %; +1.46 %]  SE 0.83 %  MDE80 2.47 %
  phase t mod 3 = 2                            n   279  Δ -0.14 %  CI [-1.73 %; +1.49 %]  SE 0.82 %  MDE80 2.42 %
  year 2024                                    n   130  Δ -0.95 %  CI [-3.83 %; +2.07 %]  SE 1.50 %  MDE80 4.46 %
  year 2025                                    n   365  Δ -1.06 %  CI [-3.41 %; +1.29 %]  SE 1.20 %  MDE80 3.56 %
  year 2026                                    n   341  Δ +0.82 %  CI [-0.35 %; +2.10 %]  SE 0.61 %  MDE80 1.82 %

(b) 4h divergence k=2 h=3 (cross), non-overlapping trades, net of 2 x 0.055 % and Bybit funding
  primary                                      n  160 (short 92)  net -0.45 %  CI [-0.77 %; -0.12 %]  gross -0.34 %  MDE80 0.49 %
  IS n 91 mean net -0.38 %; OOS n 69 mean net -0.54 %
  placebo 999 shifts >= 180 bars: mean -0.13 %, 95th +0.15 %, p 0.964
  grid k x h (cross), all cells:
  k=1 h=1                                      n  153 (short 82)  net +0.01 %  CI [-0.11 %; +0.14 %]  gross +0.12 %  MDE80 0.19 %
  k=1 h=2                                      n  135 (short 77)  net -0.03 %  CI [-0.27 %; +0.18 %]  gross +0.08 %  MDE80 0.34 %
  k=1 h=3                                      n  117 (short 69)  net -0.20 %  CI [-0.50 %; +0.11 %]  gross -0.09 %  MDE80 0.46 %
  k=1 h=4                                      n  104 (short 58)  net -0.36 %  CI [-0.70 %; -0.01 %]  gross -0.25 %  MDE80 0.53 %
  k=1 h=5                                      n   99 (short 54)  net -0.29 %  CI [-0.74 %; +0.16 %]  gross -0.19 %  MDE80 0.68 %
  k=1 h=6                                      n   87 (short 45)  net -0.31 %  CI [-1.01 %; +0.29 %]  gross -0.20 %  MDE80 0.99 %
  k=2 h=1                                      n  244 (short 130)  net -0.18 %  CI [-0.38 %; -0.00 %]  gross -0.08 %  MDE80 0.28 %
  k=2 h=2                                      n  190 (short 98)  net -0.31 %  CI [-0.60 %; -0.03 %]  gross -0.20 %  MDE80 0.42 %
  k=2 h=3                                      n  160 (short 92)  net -0.45 %  CI [-0.77 %; -0.12 %]  gross -0.34 %  MDE80 0.49 %
  k=2 h=4                                      n  141 (short 78)  net -0.50 %  CI [-0.83 %; -0.16 %]  gross -0.39 %  MDE80 0.51 %
  k=2 h=5                                      n  121 (short 70)  net -0.44 %  CI [-0.91 %; -0.00 %]  gross -0.33 %  MDE80 0.69 %
  k=2 h=6                                      n  108 (short 59)  net -0.29 %  CI [-0.76 %; +0.19 %]  gross -0.18 %  MDE80 0.71 %
  k=3 h=1                                      n  255 (short 136)  net -0.14 %  CI [-0.29 %; +0.01 %]  gross -0.03 %  MDE80 0.23 %
  k=3 h=2                                      n  201 (short 107)  net -0.21 %  CI [-0.43 %; +0.02 %]  gross -0.10 %  MDE80 0.34 %
  k=3 h=3                                      n  165 (short 85)  net -0.36 %  CI [-0.65 %; -0.08 %]  gross -0.25 %  MDE80 0.43 %
  k=3 h=4                                      n  141 (short 72)  net -0.34 %  CI [-0.67 %; +0.00 %]  gross -0.23 %  MDE80 0.51 %
  k=3 h=5                                      n  124 (short 68)  net -0.57 %  CI [-1.01 %; -0.12 %]  gross -0.46 %  MDE80 0.67 %
  k=3 h=6                                      n  109 (short 63)  net -0.36 %  CI [-0.94 %; +0.17 %]  gross -0.25 %  MDE80 0.84 %
  mode falls (delta < 0 and below its value k bars ago) n  240 (short 109)  net -0.20 %  CI [-0.43 %; +0.02 %]  gross -0.10 %  MDE80 0.34 %
  range +-0.5 %                                n  154 (short 91)  net -0.53 %  CI [-0.94 %; -0.15 %]  gross -0.42 %  MDE80 0.59 %
  range +-2 %                                  n  149 (short 80)  net -0.51 %  CI [-0.81 %; -0.22 %]  gross -0.40 %  MDE80 0.44 %
  entry one bar later                          n  160 (short 92)  net -0.33 %  CI [-0.61 %; -0.03 %]  gross -0.22 %  MDE80 0.44 %
  slippage stress +0.05 %/side                 n  160 (short 92)  net -0.55 %  CI [-0.87 %; -0.22 %]  gross -0.34 %  MDE80 0.49 %
  shorts only                                  n   92 (short 92)  net -0.33 %  CI [-0.75 %; +0.09 %]  gross -0.23 %  MDE80 0.63 %
  longs only                                   n   68 (short 0)  net -0.60 %  CI [-1.13 %; -0.07 %]  gross -0.49 %  MDE80 0.80 %
  without the 5 best trades (fragility only)   n  155 (short 89)  net -0.62 %  CI [-0.93 %; -0.32 %]  gross -0.51 %  MDE80 0.47 %

================ VERDICT (BTC; Holm over (a), (a'), (b), one-sided p)
  (a) 4h           est -1.55 % CI [-3.97 %; +0.37 %] MDE80 3.30 % (size 1.00 %) OOS +0.03 % placebo p 0.880 p 0.919 Holm 1.000 -> ◯ (power gate not passed (MDE80 above the practical size): descriptive only)
  (a') 1d          est +0.74 % CI [-0.06 %; +1.55 %] MDE80 1.21 % (size 1.00 %) OOS +0.85 % placebo p 0.079 p 0.036 Holm 0.107 -> ◯ (power gate not passed (MDE80 above the practical size): descriptive only)
  (b) divergence   est -0.04 % CI [-0.26 %; +0.19 %] MDE80 0.34 % (size 0.30 %) OOS -0.07 % placebo p 0.091 p 0.632 Holm 1.000 -> ◯ (power gate not passed (MDE80 above the practical size): descriptive only)

rss 50 MB
