"""
Grades every logged setup whose expiration date has passed, using the actual closing
price of the underlying on (or near) that date. No historical options data is needed --
for a vertical or butterfly held to expiration, the payoff is fully determined by where
the stock closed, since these are cash-settled at expiration in terms of intrinsic value.

Run this periodically (e.g. weekly) once some of your logged setups' expirations have
passed:

    python grade_backtest.py

Then see the calibration summary at the end -- it tells you whether this tool's
probability/EV estimates are actually tracking reality, or need recalibrating.
"""
import argparse
import csv
import os
from datetime import datetime, timedelta
import yfinance as yf

LOG_FILE = "paper_log.csv"  # fresh paper log; legacy backtest_log.csv is archived/corrupted


def call_vertical_payoff(spot_at_exp, long_strike, short_strike):
    """Payoff of a long call debit vertical (bull call spread) at expiration (per share)."""
    long_value = max(0.0, spot_at_exp - long_strike)
    short_value = max(0.0, spot_at_exp - short_strike)
    return long_value - short_value


def put_vertical_payoff(spot_at_exp, long_strike, short_strike):
    """Payoff of a long put debit vertical (bear put spread) at expiration (per share).
    long_strike is the higher (bought) strike, short_strike is the lower (sold) strike --
    profit increases as the stock falls."""
    long_value = max(0.0, long_strike - spot_at_exp)
    short_value = max(0.0, short_strike - spot_at_exp)
    return long_value - short_value


def credit_put_spread_value_owed(spot_at_exp, short_strike, long_strike):
    """Amount OWED at expiration on a bull put credit spread (short the HIGHER put for
    credit, long the LOWER put for protection), per share."""
    return max(0.0, short_strike - spot_at_exp) - max(0.0, long_strike - spot_at_exp)


def credit_call_spread_value_owed(spot_at_exp, short_strike, long_strike):
    """Amount OWED at expiration on a bear call credit spread (short the LOWER call for
    credit, long the HIGHER call for protection), per share."""
    return max(0.0, spot_at_exp - short_strike) - max(0.0, spot_at_exp - long_strike)


def iron_condor_value_owed(spot_at_exp, put_short_strike, put_long_strike, call_short_strike, call_long_strike):
    """Sum of both sides' value-owed -- only one side can ever be ITM at once."""
    return (credit_put_spread_value_owed(spot_at_exp, put_short_strike, put_long_strike)
            + credit_call_spread_value_owed(spot_at_exp, call_short_strike, call_long_strike))


def butterfly_payoff(spot_at_exp, low_strike, mid_strike, high_strike):
    """Payoff of a long call butterfly at expiration (per share), built from the exact
    sum of the three individual call legs (long low, short 2x mid, long high) -- this is
    the precise payoff formula, not a triangular approximation."""
    low_value = max(0.0, spot_at_exp - low_strike)
    mid_value = max(0.0, spot_at_exp - mid_strike)
    high_value = max(0.0, spot_at_exp - high_strike)
    return low_value - (2 * mid_value) + high_value


def straddle_payoff(spot_at_exp, strike):
    """Payoff of a long straddle (long call + long put, same strike) at expiration."""
    return max(0.0, spot_at_exp - strike) + max(0.0, strike - spot_at_exp)


def strangle_payoff(spot_at_exp, call_strike, put_strike):
    """Payoff of a long strangle (long OTM call + long OTM put) at expiration."""
    return max(0.0, spot_at_exp - call_strike) + max(0.0, put_strike - spot_at_exp)


def long_call_payoff(spot_at_exp, strike):
    """Payoff of a long call at expiration."""
    return max(0.0, spot_at_exp - strike)


def long_put_payoff(spot_at_exp, strike):
    """Payoff of a long put at expiration."""
    return max(0.0, strike - spot_at_exp)


def get_closing_price_near(ticker, date_str):
    """Pulls the stock's closing price on the given date, falling back to the nearest
    prior trading day within a week if the exact date isn't a trading day (holiday, etc)."""
    target = datetime.strptime(date_str, "%Y-%m-%d")
    start = target - timedelta(days=7)
    end = target + timedelta(days=1)
    hist = yf.Ticker(ticker).history(start=start.strftime("%Y-%m-%d"), end=end.strftime("%Y-%m-%d"))
    if hist.empty:
        return None
    return float(hist['Close'].iloc[-1])


def grade_log(log_file=LOG_FILE):
    if not os.path.exists(log_file):
        print(f"No {log_file} found -- run the screener first to generate some setups.")
        return

    with open(log_file, "r", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []
        if "schema_version" not in fieldnames or "paper_only" not in fieldnames:
            print(f"Refusing to grade {log_file}: not a paper-log schema file.")
            return
        rows = list(reader)

    today = datetime.now()
    graded_count = 0
    error_count = 0
    not_gradable_count = 0

    for row in rows:
        if row.get("graded") in ("yes", "error", "not_gradable"):
            continue
        try:
            exp_date = datetime.strptime(row["expiration"], "%Y-%m-%d")
        except (ValueError, KeyError):
            continue
        if exp_date > today:
            continue  # not expired yet, nothing to grade

        ticker = row["ticker"]

        # Calendar spreads can never be graded from a stock closing price alone --
        # their payoff depends on a historical option price at an interim date.
        if row["type"] == "Calendar Spread":
            row["graded"] = "not_gradable"
            not_gradable_count += 1
            continue

        spot_at_exp = get_closing_price_near(ticker, row["expiration"])
        if spot_at_exp is None:
            print(f" [!] {ticker}: couldn't get a closing price near {row['expiration']}, skipping")
            continue

        # Some rows logged between 2026-07-10 and 2026-07-27 were written with missing/
        # corrupted fields (net_cost blank, etc.) from a bug in that window's logging
        # code -- see TODO.md's 2026-07-28/29 session log. Don't let one bad row crash
        # the whole run and block every good row after it; mark it and move on.
        try:
            net_cost = float(row["net_cost"])
            if row["type"] == "Debit Vertical":
                option_type = (row.get("option_type") or "call").strip().lower()  # old rows default to call
                if option_type == "put":
                    payoff = put_vertical_payoff(spot_at_exp, float(row["long_strike"]), float(row["short_strike"]))
                else:
                    payoff = call_vertical_payoff(spot_at_exp, float(row["long_strike"]), float(row["short_strike"]))
            elif row["type"] == "Butterfly Pin":
                payoff = butterfly_payoff(spot_at_exp, float(row["low_strike"]), float(row["mid_strike"]), float(row["high_strike"]))
            elif row["type"] == "Long Straddle":
                payoff = straddle_payoff(spot_at_exp, float(row["strike"]))
            elif row["type"] == "Long Strangle":
                payoff = strangle_payoff(spot_at_exp, float(row["call_strike"]), float(row["put_strike"]))
            elif row["type"] == "Long Call":
                payoff = long_call_payoff(spot_at_exp, float(row["strike"]))
            elif row["type"] == "Long Put":
                payoff = long_put_payoff(spot_at_exp, float(row["strike"]))
            elif row["type"] == "Credit Put Spread":
                value_owed = credit_put_spread_value_owed(spot_at_exp, float(row["short_strike"]), float(row["long_strike"]))
                payoff = net_cost - value_owed
            elif row["type"] == "Credit Call Spread":
                value_owed = credit_call_spread_value_owed(spot_at_exp, float(row["short_strike"]), float(row["long_strike"]))
                payoff = net_cost - value_owed
            elif row["type"] == "Iron Condor":
                value_owed = iron_condor_value_owed(
                    spot_at_exp, float(row["put_strike"]), float(row["put_long_strike"]),
                    float(row["call_strike"]), float(row["call_long_strike"])
                )
                payoff = net_cost - value_owed
            else:
    continue
except (ValueError, KeyError, TypeError) as e:
    print(f" [!] {ticker} {row['type']} (logged {row.get('run_date', '?')}, exp {row['expiration']}): "
          f"missing/corrupted field, can't grade -- marking as error ({e})")
    row["graded"] = "error"
    error_count += 1
    continue

                payoff = call_vertical_payoff(spot_at_exp, float(row["long_strike"]), float(row["short_strike"]))
        elif row["type"] == "Butterfly Pin":
            payoff = butterfly_payoff(spot_at_exp, float(row["low_strike"]), float(row["mid_strike"]), float(row["high_strike"]))
        elif row["type"] == "Long Straddle":
            payoff = straddle_payoff(spot_at_exp, float(row["strike"]))
        elif row["type"] == "Long Strangle":
            payoff = strangle_payoff(spot_at_exp, float(row["call_strike"]), float(row["put_strike"]))
        elif row["type"] == "Long Call":
            payoff = long_call_payoff(spot_at_exp, float(row["strike"]))
        elif row["type"] == "Long Put":
            payoff = long_put_payoff(spot_at_exp, float(row["strike"]))
        elif row["type"] == "Credit Put Spread":
            value_owed = credit_put_spread_value_owed(spot_at_exp, float(row["short_strike"]), float(row["long_strike"]))
            payoff = net_cost - value_owed
        elif row["type"] == "Credit Call Spread":
            value_owed = credit_call_spread_value_owed(spot_at_exp, float(row["short_strike"]), float(row["long_strike"]))
            payoff = net_cost - value_owed
        elif row["type"] == "Iron Condor":
            value_owed = iron_condor_value_owed(
                spot_at_exp, float(row["put_strike"]), float(row["put_long_strike"]),
                float(row["call_strike"]), float(row["call_long_strike"])
            )
            payoff = net_cost - value_owed
        elif row["type"] == "Calendar Spread":
            row["graded"] = "not_gradable"
            graded_count += 1
            continue
        else:
=======
                continue
        except (ValueError, KeyError, TypeError) as e:
            print(f" [!] {ticker} {row['type']} (logged {row.get('run_date', '?')}, exp {row['expiration']}): "
                  f"missing/corrupted field, can't grade -- marking as error ({e})")
            row["graded"] = "error"
            error_count += 1
>>>>>>> 2b0e3b2 (Harden grade_backtest.py and load_portfolio() against corrupted data)
            continue

        if row["type"] in ("Credit Put Spread", "Credit Call Spread", "Iron Condor"):
            pnl = payoff * 100
        else:
            pnl = (payoff - net_cost) * 100  # per 1 contract
        row["actual_spot_at_exp"] = f"{spot_at_exp:.2f}"
        row["actual_payoff"] = f"{payoff:.2f}"
        row["actual_pnl"] = f"{pnl:.2f}"
        row["win"] = "yes" if pnl > 0 else "no"
        row["graded"] = "yes"
        graded_count += 1

    if graded_count or error_count or not_gradable_count:
        with open(log_file, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

    print(f"\nGraded {graded_count} newly-expired setups this run.")
    if not_gradable_count:
        print(f"Marked {not_gradable_count} expired calendar spread(s) as not_gradable (no free data to grade them).")
    if error_count:
        print(f"Marked {error_count} expired row(s) as error -- corrupted/missing data from the logging bug active "
              f"2026-07-10 through 2026-07-27 (see TODO.md). These are now skipped permanently and won't be "
              f"retried or block future runs.")
    print_calibration_report(rows)


def print_calibration_report(rows):
    graded = [r for r in rows if r.get("graded") == "yes" and r.get("actual_pnl")]
    if not graded:
        print("No graded setups yet -- nothing to report on. Check back once some expirations have passed.")
        return

    print("\n" + "=" * 60)
    print("CALIBRATION REPORT")
    print("=" * 60)

    buckets = [
        ("Bull Call Verticals", lambda r: r["type"] == "Debit Vertical" and (r.get("direction") or "bullish") == "bullish"),
        ("Bear Put Verticals", lambda r: r["type"] == "Debit Vertical" and r.get("direction") == "bearish"),
        ("Butterflies (Neutral)", lambda r: r["type"] == "Butterfly Pin"),
        ("Long Straddles (Neutral, Cheap IV)", lambda r: r["type"] == "Long Straddle"),
        ("Long Strangles (Neutral, Cheap IV)", lambda r: r["type"] == "Long Strangle"),
        ("Long Calls (Bullish, Cheap IV)", lambda r: r["type"] == "Long Call"),
        ("Long Puts (Bearish, Cheap IV)", lambda r: r["type"] == "Long Put"),
        ("Credit Put Spreads", lambda r: r["type"] == "Credit Put Spread"),
        ("Credit Call Spreads", lambda r: r["type"] == "Credit Call Spread"),
        ("Iron Condors", lambda r: r["type"] == "Iron Condor"),
    ]

    for label, match_fn in buckets:
        subset = [r for r in graded if match_fn(r)]
        if not subset:
            continue
        wins = [r for r in subset if r["win"] == "yes"]
        avg_pnl = sum(float(r["actual_pnl"]) for r in subset) / len(subset)
        avg_predicted_prob = sum(float(r["prob_profit"]) for r in subset) / len(subset)
        actual_win_rate = len(wins) / len(subset)
        print(f"\n{label} (n={len(subset)}):")
        print(f"  Avg predicted probability of profit: {avg_predicted_prob*100:.1f}%")
        print(f"  Actual win rate:                      {actual_win_rate*100:.1f}%")
        print(f"  Average P/L per contract:              ${avg_pnl:+.2f}")
        gap = (actual_win_rate - avg_predicted_prob) * 100
        if abs(gap) > 15:
            calibration_direction = "overconfident" if gap < 0 else "underconfident"
            print(f"  --> Model looks {calibration_direction} by ~{abs(gap):.0f} points on this type.")
        else:
            print(f"  --> Reasonably well calibrated (within 15 points).")

    print_earnings_window_report(graded)

    print(f"\nTotal graded: {len(graded)}. More data = more reliable calibration -- keep running the screener and re-grading over time.")


def print_earnings_window_report(graded):
    """Splits CHEAP-IV setups (Long Call/Put/Straddle/Strangle -- the types gated on
    regime['iv_regime'] == 'cheap') by whether an earnings date fell inside the 20-day
    realized-vol lookback window used to call that IV 'cheap'. Answers directly whether
    the earnings-gap distortion in the IV/RV ratio has actually been costing win rate,
    instead of leaving it as a theory. Only meaningful once rows logged after the
    earnings_in_window fix (July 2026) start getting graded -- older rows will have this
    field blank and fall into the 'unknown' bucket."""
    cheap_iv_types = {"Long Call", "Long Put", "Long Straddle", "Long Strangle"}
    cheap_iv_rows = [r for r in graded if r.get("type") in cheap_iv_types]
    if not cheap_iv_rows:
        return

    def flag(r):
        v = (r.get("earnings_in_window") or "").strip().lower()
        if v in ("true", "1", "yes"):
            return "in_window"
        if v in ("false", "0", "no"):
            return "clean"
        return "unknown"

    print("\n" + "=" * 60)
    print("CHEAP-IV / EARNINGS-WINDOW REPORT")
    print("=" * 60)
    for bucket_label, bucket_key in [
        ("Earnings date WAS in the RV lookback window", "in_window"),
        ("Earnings date was NOT in the RV lookback window", "clean"),
        ("Unknown (pre-fix rows, or earnings lookup failed)", "unknown"),
    ]:
        subset = [r for r in cheap_iv_rows if flag(r) == bucket_key]
        if not subset:
            continue
        wins = [r for r in subset if r["win"] == "yes"]
        avg_pnl = sum(float(r["actual_pnl"]) for r in subset) / len(subset)
        actual_win_rate = len(wins) / len(subset)
        print(f"\n{bucket_label} (n={len(subset)}):")
        print(f"  Actual win rate:           {actual_win_rate*100:.1f}%")
        print(f"  Average P/L per contract:  ${avg_pnl:+.2f}")


if __name__ == "__main__":
    grade_log()