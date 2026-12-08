# Options Intelligence Desk — paper-only revival

A desktop-first, **paper-only** options screener. It has no broker connection and
no order-execution code. The clean revival defaults are deliberately narrow:

- **Strategy:** debit verticals only (bull call / bear put). Long options, credit
  spreads, iron condors, butterflies, straddles/strangles, and calendars remain in
  the code as experimental/disabled until separately reviewed and enabled.
- **Universe:** a trimmed 43-ticker liquid core (`PAPER_UNIVERSE`), configurable
  from the CLI. Leveraged/inverse ETFs are excluded from the paper universe.
- **Data:** yfinance (free, delayed, rate-limited). Scans are blocked outside the
  regular session (Mon–Fri 09:30–16:00 ET) and tickers whose latest daily spot bar
  is not from the current ET date are rejected, unless `--allow-stale-data` is
  explicitly used for a flagged stale-data test.
- **IV:** missing or placeholder IV is rejected. The scanner never substitutes a
  fabricated default IV.
- **Dividend yield:** Yahoo/yfinance `dividendYield` is treated as percentage
  points (`0.47` means 0.47%, `1.0` means 1.0%). Missing, non-finite, or
  implausibly large yields are treated as 0 rather than distorting the forward
  price.
- **EV:** expected value integrates the actual expiration payoff over the model
  distribution (closed-form Black-Scholes leg values; numeric integration for the
  experimental calendar). It does **not** use the old binary
  `prob × max_profit − (1−prob) × max_loss` approximation. Entry pricing crosses
  the spread (buy ask / sell bid), so negative EV means the model sees no edge
  after spread cost. Debit verticals are valued leg-by-leg at each leg's own IV
  (skew-aware); flat average IV manufactures phantom edge under normal put skew.
  Profit probability uses IV interpolated to the breakeven strike from the same
  skew curve. Displayed probability is risk-neutral, not a real-world forecast.

## Small paper scan

Kevin does not need to be home during market hours for the weekly calibration
run. Muse runs the scheduled paper scan during regular market hours
(Wednesdays about 2:55 p.m. ET), grades expired rows, appends new paper rows,
and reports the result for Kevin to read later.

The commands below are only for running a scan locally yourself. Install
dependencies, then run a small scan during regular market hours:

```powershell
pip install -r requirements.txt
python options_bot.py --paper-scan --tickers SPY,QQQ,IWM,AAPL,MSFT,NVDA,AMD,META,AMZN,GOOGL
```

Omit `--tickers` to scan the full 43-ticker paper core. The interactive menu is
still available with `python options_bot.py`; choose track 2 for the paper scan.

## Fresh paper log

New candidates go to `paper_log.csv` (schema v1), never to the legacy
`backtest_log.csv`. The legacy log is archived as-is; it contains column-shifted
rows and is not repaired or appended to in this revival.

The paper logger:

- refuses to append if an existing file header does not exactly match schema v1;
- dedupes first-seen by ticker/type/direction/expiration/strikes, across runs and
  within a batch;
- records `paper_only`, schema version, data timestamp, spot-bar date, stale flag,
  model IV, probability, and EV;
- writes locally only. There is no GitHub-token log sync in the paper path.

## Paper calibration workflow

Calibration means checking whether the model's predictions match later outcomes.
It does not prove an edge by itself; it proves whether the probability and EV
numbers are honest enough to evaluate.

1. Run the paper scan during regular market hours. New setups are appended to
   `paper_log.csv`; repeats are deduped.
2. Repeat on a regular cadence, such as weekly, to build a sample across
   different market days. Keep one paper log; do not split the sample across
   machines or files.
3. After expirations pass, grade expired setups before the next scan:

```powershell
python grade_backtest.py
```

4. Compare predicted probability and EV with actual terminal outcomes. For
   example, setups predicted near 40% profit probability should win roughly
   40% of the time if the model is calibrated. EV near zero or slightly
   negative after crossing the spread is expected for fairly priced liquid
   verticals.
5. Suggested starting bar before considering real money: 50+ graded, deduped
   setups with predicted-vs-actual calibration within about 10 percentage
   points, plus a separately decided maximum risk per trade.

Grading uses the underlying close near expiration and the exact terminal payoff.
Calendar spreads are marked `not_gradable` (they are disabled in the paper phase).

Rows from invalid model runs are preserved in dated
`paper_log_quarantine_*.csv` files with explanatory notes. Quarantined rows are
evidence of a bug, not calibration data: do not grade them or include them in
predicted-vs-actual results.

## Tests

Offline unit tests cover fair-price EV ≈ 0 across supported/experimental strategy
shapes, paper-log schema validation and dedupe, market-hours/staleness guards,
missing-IV/crossed-quote rejection, and paper defaults:

```powershell
python -m unittest discover -s tests -v
```

## Files

| File | Purpose |
|---|---|
| `options_bot.py` | Paper screener + legacy read-only portfolio tracker |
| `paper_log.csv` | Fresh paper candidate log (schema v1) |
| `paper_log_quarantine_*.csv` | Invalid paper rows preserved for audit; do not grade |
| `grade_backtest.py` | Grades expired paper setups and reports calibration |
| `tests/test_options_bot.py` | Offline regression tests |
| `diagnose_scan.py` | One-ticker data-pipeline diagnostic |
| `streamlit_app.py` | Optional web view; desktop CLI is the supported paper path |
| `log_trade.py` | Legacy portfolio.json helper (not part of paper scanning) |
| `backtest_log.csv` | Legacy archived log; corrupted rows, do not append |
| `migrate_backtest_log.py` | Legacy migration tool; do not use on `paper_log.csv` |

For the optional Streamlit view, install `requirements-streamlit.txt`. It calls the
same paper-only screener defaults. Do not expose portfolio secrets in a public app.

## Safety / remaining decisions

- No real-money use is authorized by this revival. Before any real money, set a
  paper sample size and calibration bar (for example, 50+ graded deduped setups
  with predicted-vs-actual calibration within about 10 points) and a maximum risk
  per trade.
- An old Schwab OAuth `token.json` remains in public git history. The token is
  long expired, but if the Schwab developer app still exists, revoke/rotate its
  keys. The deprecated Schwab refresh script has been removed.
- `portfolio.json` remains gitignored and must never be committed.
