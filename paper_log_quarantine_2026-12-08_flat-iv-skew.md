# Quarantined paper rows — 2026-12-08 flat-IV skew distortion

`paper_log_quarantine_2026-12-08_flat-iv-skew.csv` preserves the 33 paper rows
logged by the corrected-dividend 2026-12-08 14:40 ET rerun.

Reason: debit verticals were valued at one flat average IV for both legs. Under
normal put skew the lower-strike short put carries higher IV than the long put,
so flattening the skew overvalued bear put verticals and inflated EV and
ranking (for example SPY printed EV +$0.54 while leg-IV fair value was about
$1.45 against a $1.50 entry debit). Probability also used a single leg IV
rather than IV interpolated to breakeven from the same skew curve.

These rows are evidence only. Do not grade them or use them for
paper-performance calibration. `paper_log.csv` was reset to its schema header
before the skew-aware rerun.
