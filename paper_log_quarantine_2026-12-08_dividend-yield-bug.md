# Quarantined paper rows — 2026-12-08 dividend-yield bug

`paper_log_quarantine_2026-12-08_dividend-yield-bug.csv` preserves the 32 paper rows
logged by the 2026-12-08 14:35 ET small scan before the dividend-yield fix.

Reason: Yahoo/yfinance `dividendYield` values are percentage points
(for example, `0.47` means 0.47%). The old normalization treated values at or
below `1.0` as decimals, so yields such as 0.47%, 0.85%, and 1.0% were modeled
as 47%, 85%, and 100%. That distorted forward prices, expected values,
probabilities, and exit/stop calculations.

These rows are evidence only. Do not grade them or use them for paper-performance
calibration. `paper_log.csv` was reset to its schema header before the corrected
rerun.
