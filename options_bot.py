import argparse
try:
    import yfinance as yf
except ImportError:  # allow --help/tests without market-data dependency installed
    yf = None
import pandas as pd
import json
import os
import math
import random
import logging
logging.getLogger("yfinance").setLevel(logging.CRITICAL)  # ETFs have no earnings dates --
# yfinance logs a misleading "may be delisted" warning for every one of them on every
# scan. This isn't an error condition (handled fine by the try/except in the earnings
# helpers below), just noisy console output for something totally expected.
import time
import threading
import csv
from datetime import datetime, timedelta
from statistics import NormalDist
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

PORTFOLIO_FILE = "portfolio.json"
# Live market data (quotes, expirations, option chains) comes from yfinance -- free,
# no account/funding requirement, no OAuth token to babysit. Tradier (required a funded
# brokerage account for production access) and Schwab (required a live browser login
# every 7 days for its OAuth refresh token) were both tried and dropped for this reason.
# Known tradeoff, carried over from the pre-Tradier era: Streamlit Cloud's shared IPs can
# get rate-limited/blocked by Yahoo Finance. Not an issue for local desktop runs.

# Liquid universe: top ~200 S&P 500 companies by market cap (covers nearly all Nasdaq 100
# names too, since those are dominated by the same mega-caps) + the standard heavily-traded
# ETF universe. This is the RAW candidate pool -- filter_liquid_universe() below cuts it
# down to genuinely tradable names by real volume/price before any options data is pulled.
_regime_counts_lock = threading.Lock()
_regime_counts = {}  # (trend, iv_regime) -> count. Diagnostic only -- lets run_bulk_screener
# report how many tickers actually landed in each regime bucket, so "zero credit spreads
# found today" can be told apart from "the regime that would trigger them never
# occurred" vs. "it occurred but the strike/delta/credit filters rejected everything."
# Reset at the start of every run_bulk_screener() call; read at the end.


def _record_regime(trend, iv_regime):
    with _regime_counts_lock:
        key = f"{trend}/{iv_regime}"
        _regime_counts[key] = _regime_counts.get(key, 0) + 1


CREDIT_SPREAD_TARGET_DELTA = 0.225  # midpoint of the .20-.25 delta band from the
# Algo-Aware Strategy Framework -- places the short strike far enough out that
# short-term algorithmic noise rarely threatens the breakeven, without giving up so
# much premium that the trade isn't worth taking.
CREDIT_SPREAD_TAKE_PROFIT_PCT = 0.50  # close/take profit once 50% of max credit is captured
CREDIT_SPREAD_STOP_LOSS_MULTIPLE = 2.0  # close if unrealized loss reaches 2x the credit
# received (i.e. cost to close = 3x net credit) -- standard retail credit-spread risk
# rule. Unlike STOP_LOSS_PCT (debit side, expressed as % of premium PAID), credit
# spreads have no "premium paid" to lose a percentage of -- the natural unit here is
# multiples of premium COLLECTED, since max loss (width - credit) can be much larger
# than the credit itself.


def select_strike_by_delta(df, target_delta=CREDIT_SPREAD_TARGET_DELTA):
    """Given atm_calls or atm_puts, returns the row whose |delta| is closest to
    target_delta, as a dict. Falls back to None if no rows have delta data at all --
    Tradier's greeks feed can be intermittently unavailable, especially for
    illiquid/newly-listed contracts, and callers must handle that gracefully rather
    than assume delta is always present just because it was requested."""
    if df.empty or 'delta' not in df.columns:
        return None
    valid = df[df['delta'].notna()].copy()
    if valid.empty:
        return None
    valid['delta_dist'] = (valid['delta'].abs() - target_delta).abs()
    return valid.loc[valid['delta_dist'].idxmin()].to_dict()


def next_strike_further_otm(df, short_strike, side):
    """Finds the next available strike further out-of-the-money than short_strike, for
    selecting the protective long leg of a credit spread. side='put' means further OTM
    = lower strike; side='call' means further OTM = higher strike. Returns the CLOSEST
    such strike (tightest available wing), not an arbitrary fixed width. Returns None if
    there's no further strike available (short strike is already at the edge of the
    chain)."""
    if side == 'put':
        candidates = df[df['strike'] < short_strike].sort_values('strike', ascending=False)
    else:
        candidates = df[df['strike'] > short_strike].sort_values('strike', ascending=True)
    if candidates.empty:
        return None
    return candidates.iloc[0].to_dict()


STOP_LOSS_PCT = 0.50  # Cut a losing long-premium position once it's lost this fraction
# of what you paid, rather than riding it toward a full loss. Long options/debit spreads
# can never lose more than the premium -- this isn't about avoiding catastrophic loss,
# it's capital discipline: a position that's already lost half its value before
# expiration usually keeps bleeding, and that capital is generally better redeployed into
# the next signal than held hoping for a reversal. 50% is a reasonable, common default --
# not derived from this bot's own backtest data yet, so treat it as a starting point to
# validate once enough graded trades exist to check whether cutting at 50% actually beats
# holding to expiration for this strategy mix.
#
# IMPORTANT KNOWN BIAS: the displayed stop-loss PRICE (see exit_price_for_target calls
# below) is computed assuming today's full time-to-expiration holds constant -- same
# simplification as the profit-target exit price. For a profit target that makes the
# number too CONSERVATIVE (needs a bigger move than reality). For a stop-loss it's the
# opposite and more dangerous: it makes the number too OPTIMISTIC. Theta decay alone
# erodes value over time even with zero adverse price movement, so the real STOP_LOSS_PCT
# loss can arrive with a smaller price move than this number implies, especially later in
# the trade's life. Treat the displayed stop price as a rough outer bound, not a precise
# trigger -- and don't wait for price alone to hit it if the position's actual current
# value has already crossed the loss threshold.

UNIVERSE = [
    "AAL", "AAPL", "ABBV", "ABNB", "ABT", "ACN", "ADBE", "ADI", "ADP",
    "AEP", "AFL", "AJG", "ALL", "AMAT", "AMD", "AMGN", "AMT",
    "AMZN", "ANET", "AON", "APD", "APH", "APO", "APP", "ARKK",
    "AVGO", "AXP", "BA", "BAC", "BKNG", "BLK", "BMY", "BNY",
    "BRK.B", "BSX", "BX", "C", "CAT", "CB", "CDNS", "CEG",
    "CI", "CL", "CMCSA", "CME", "CMI", "COF", "COHR", "COIN", "COP",
    "COST", "CRH", "CRM", "CRWD", "CSCO", "CSX", "CTAS", "CVS",
    "CVX", "D", "DAL", "DASH", "DDOG", "DE", "DELL", "DHR", "DIA",
    "DIS", "DLR", "DUK", "ECL", "EEM", "ELV", "EMR", "EOG",
    "EQIX", "ETN", "EWJ", "EWZ", "FCX", "FDX", "FIX", "FTNT",
    "FXI", "GD", "GDX", "GDXJ", "GE", "GEV", "GILD", "GLD",
    "GLW", "GM", "GOOG", "GOOGL", "GS", "GWW", "HCA", "HD",
    "HLT", "HON", "HONA", "HOOD", "HWM", "HYG", "IBB", "IBM",
    "ICE", "INTC", "INTU", "ISRG", "ITB", "ITW", "IWM", "IYR",
    "JCI", "JETS", "JNJ", "JPM", "KKR", "KLAC", "KMI", "KO",
    "KRE", "KWEB", "LIN", "LLY", "LMT", "LOW", "LQD", "LRCX",
    "MA", "MAR", "MCD", "MCK", "MCO", "MDLZ", "MDT", "META",
    "MMM", "MNST", "MO", "MPC", "MPWR", "MRK", "MRSH", "MRVL",
    "MS", "MSFT", "MSI", "MU", "NEE", "NEM", "NFLX", "NKE",
    "NOC", "NOW", "NSC", "NVDA", "NXPI", "ORCL", "ORLY", "PANW",
    "PCAR", "PEP", "PFE", "PG", "PGR", "PH", "PLD", "PLTR",
    "PM", "PNC", "PSX", "PWR", "PYPL", "QCOM", "QQQ", "RCL", "REGN",
    "ROST", "RSG", "RTX", "SBUX", "SCHW", "SHW", "SLB", "SLV",
    "SMH", "SNDK", "SNPS", "SO", "SOXL", "SOXS", "SOXX", "SPG",
    "SPGI", "SPY", "SQ", "SQQQ", "STX", "SYK", "T", "TDG", "TFC",
    "TJX", "TLT", "TMO", "TMUS", "TQQQ", "TRV", "TSLA", "TSM", "TT",
    "TXN", "UAL", "UBER", "UNG", "UNH", "UNP", "UPS", "URI", "USB",
    "USO", "UVXY", "V", "VLO", "VNQ", "VRT", "VRTX", "VXX",
    "VZ", "WBD", "WDC", "WELL", "WFC", "WM", "WMB", "WMT",
    "XBI", "XHB", "XLB", "XLC", "XLE", "XLF", "XLI", "XLK",
    "XLP", "XLRE", "XLU", "XLV", "XLY", "XOM", "XOP",
]

# Clean paper-only revival defaults. The full legacy UNIVERSE above is retained for
# reference/experiments, but the default scan uses this trimmed liquid core and only
# debit verticals. Other strategy code remains available for tests/future review and
# is explicitly experimental until separately enabled after paper calibration.
PAPER_ONLY = True
PAPER_UNIVERSE = [
    "SPY", "QQQ", "IWM", "DIA", "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL",
    "AVGO", "AMD", "NFLX", "TSLA", "JPM", "BAC", "XOM", "CVX", "UNH", "LLY",
    "COST", "WMT", "HD", "PG", "MA", "V", "ORCL", "CRM", "ADBE", "QCOM",
    "TXN", "AMGN", "IBM", "GE", "CAT", "BA", "DIS", "NKE", "SBUX", "PYPL",
    "UBER", "PLTR", "COIN",
]
ENABLED_PAPER_STRATEGIES = {"Debit Vertical"}
EXPERIMENTAL_STRATEGIES = {
    "Long Call", "Long Put", "Credit Put Spread", "Credit Call Spread",
    "Long Straddle", "Long Strangle", "Iron Condor", "Butterfly Pin",
    "Calendar Spread",
}
MARKET_TZ = ZoneInfo("America/New_York")

MIN_AVG_VOLUME = 1_000_000   # avg daily shares traded -- proxy for tight bid/ask spreads
MIN_PRICE = 10.0             # skip penny-priced noise

LEGACY_BACKTEST_LOG_FILE = "backtest_log.csv"  # archived/corrupted; never appended to
BACKTEST_LOG_FILE = LEGACY_BACKTEST_LOG_FILE
PAPER_LOG_FILE = "paper_log.csv"
PAPER_LOG_SCHEMA_VERSION = "1"
PAPER_LOG_COLUMNS = [
    "schema_version", "paper_only", "run_date", "data_as_of", "spot_date", "data_stale",
    "ticker", "type", "option_type", "direction", "expiration", "near_expiration", "spot_at_scan",
    "long_strike", "short_strike", "low_strike", "mid_strike", "high_strike",
    "strike", "call_strike", "put_strike", "call_long_strike", "put_long_strike",
    "net_cost", "max_profit", "prob_profit", "ev", "model_iv", "iv_rv_ratio",
    "earnings_in_window", "jump_adjusted",
    "graded", "actual_spot_at_exp", "actual_payoff", "actual_pnl", "win"
]
# Retained only so legacy migration/inspection code has the old schema name available.
BACKTEST_LOG_COLUMNS = [
    "run_date", "ticker", "type", "option_type", "direction", "expiration", "near_expiration", "spot_at_scan",
    "long_strike", "short_strike", "low_strike", "mid_strike", "high_strike",
    "strike", "call_strike", "put_strike", "call_long_strike", "put_long_strike",
    "net_cost", "max_profit", "prob_profit", "ev", "iv_rv_ratio", "earnings_in_window", "jump_adjusted",
    "graded", "actual_spot_at_exp", "actual_payoff", "actual_pnl", "win"
]
PAPER_LOG_DEDUPE_FIELDS = [
    "ticker", "type", "option_type", "direction", "expiration", "near_expiration",
    "long_strike", "short_strike", "low_strike", "mid_strike", "high_strike",
    "strike", "call_strike", "put_strike", "call_long_strike", "put_long_strike",
]


def _paper_log_key(row):
    """Stable first-seen dedupe key; numeric strikes compare by value, not formatting."""
    key = []
    for field in PAPER_LOG_DEDUPE_FIELDS:
        value = row.get(field, "")
        try:
            value = f"{float(value):.4f}" if value not in ("", None) else ""
        except (TypeError, ValueError):
            value = str(value).strip()
        key.append(value)
    return tuple(key)


def log_setups_to_csv(setups, log_file=PAPER_LOG_FILE):
    """Append paper candidates to the fresh paper log.

    Safety rules learned from the corrupted legacy log:
    - an existing non-empty file must have the exact current header, otherwise this
      raises ValueError and writes nothing;
    - setups are deduped first-seen by ticker/type/direction/expiration/strikes,
      both against the existing file and within the incoming batch;
    - no GitHub-token sync and no broker/order path exists here.
    Returns the number of new rows written.
    """
    run_date = datetime.now(MARKET_TZ).strftime("%Y-%m-%d")
    existing_rows = []
    file_exists = os.path.exists(log_file) and os.path.getsize(log_file) > 0
    if file_exists:
        with open(log_file, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames != PAPER_LOG_COLUMNS:
                raise ValueError(
                    f"Refusing to append to {log_file}: header does not match "
                    f"paper log schema v{PAPER_LOG_SCHEMA_VERSION}. "
                    "Archive/rename that file or start a new paper log."
                )
            existing_rows = list(reader)

    seen = {_paper_log_key(row) for row in existing_rows}
    new_rows = []
    for setup in setups:
        row = {col: setup.get(col, "") for col in PAPER_LOG_COLUMNS}
        row["schema_version"] = PAPER_LOG_SCHEMA_VERSION
        row["paper_only"] = "yes"
        row["run_date"] = run_date
        row["graded"] = "no"
        key = _paper_log_key(row)
        if key in seen:
            continue
        seen.add(key)
        new_rows.append(row)

    with open(log_file, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=PAPER_LOG_COLUMNS)
        if not file_exists:
            writer.writeheader()
        writer.writerows(new_rows)
    return len(new_rows)


def log_setups(setups, log_file=PAPER_LOG_FILE):
    """Log paper candidates locally. Desktop-first by design; no token sync."""
    return log_setups_to_csv(setups, log_file=log_file)


def filter_liquid_universe(tickers, progress=print):
    """Cuts the raw universe down to genuinely liquid names using a batch quote
    endpoint (a handful of calls for the whole universe), BEFORE spending option-chain
    calls on names that wouldn't qualify anyway. Real options IV/liquidity is still checked
    per-ticker later in scan_single_ticker -- this stage only screens on price/volume."""
    liquid = []
    batch_size = 100
    for i in range(0, len(tickers), batch_size):
        batch = tickers[i:i + batch_size]
        try:
            hist = _yf_retry(lambda: yf.download(batch, period="1mo", group_by="ticker", progress=False,
                                                   threads=True, auto_adjust=False))
        except Exception as e:
            progress(f" [!] Liquidity batch {i}-{i+batch_size}: {e}")
            continue
        for sym in batch:
            try:
                sub = hist[sym] if len(batch) > 1 else hist
                if sub.empty or 'Close' not in sub or sub['Close'].dropna().empty:
                    continue
                price = sub['Close'].dropna().iloc[-1]
                avg_vol = sub['Volume'].dropna().mean()
                if price >= MIN_PRICE and avg_vol >= MIN_AVG_VOLUME:
                    liquid.append(sym)
            except Exception:
                continue  # one bad symbol in a batch shouldn't drop the whole batch
    return liquid

class PortfolioLoadError(Exception):
    """Raised when portfolio.json (or the PORTFOLIO_JSON secret) EXISTS but isn't valid
    JSON -- distinct from load_portfolio() returning None, which means no portfolio
    config was found at all. These are two very different problems ('you have no
    positions configured' vs. 'your positions file is broken and needs a syntax fix')
    and got flattened into the same generic 'not found or is empty' message before this
    fix -- actively misleading the one time it mattered (see TODO.md: real portfolio.json
    syntax errors have already happened live). Callers should catch this and surface the
    real parse error instead."""
    pass


def load_portfolio():
    # On Streamlit Cloud, real position data comes from a secret (never committed to the
    # public repo). Locally, the CLI keeps reading portfolio.json as before.
    inline_json = os.getenv("PORTFOLIO_JSON")
    if inline_json:
        try:
            return json.loads(inline_json)
        except Exception as e:
            print(f" [!] PORTFOLIO_JSON secret is not valid JSON: {e}")
            raise PortfolioLoadError(f"PORTFOLIO_JSON secret is not valid JSON: {e}") from e
    if not os.path.exists(PORTFOLIO_FILE):
        return None
    try:
        with open(PORTFOLIO_FILE, "r") as f:
            return json.load(f)
    except Exception as e:
        print(f" [!] {PORTFOLIO_FILE} exists but isn't valid JSON: {e}")
        raise PortfolioLoadError(f"{PORTFOLIO_FILE} exists but isn't valid JSON: {e}") from e

def get_macro_expiration(expirations):
    """Prefers the standard monthly expiration (3rd Friday) inside the 30-75 day window,
    since monthly contracts carry far deeper open interest than nearby weeklies. Falls back
    to the first available date in the window if no monthly expiration is found."""
    current_date = datetime.now()
    min_date = current_date + timedelta(days=30)
    max_date = current_date + timedelta(days=75)
    candidates = []
    for date_str in expirations:
        try:
            exp_date = datetime.strptime(date_str, "%Y-%m-%d")
            if min_date <= exp_date <= max_date:
                candidates.append((date_str, exp_date))
        except:
            continue
    if not candidates:
        return None
    for date_str, exp_date in candidates:
        if exp_date.weekday() == 4 and 15 <= exp_date.day <= 21:  # 3rd Friday of the month
            return date_str
    return candidates[0][0]  # no monthly in range, fall back to first available

def get_near_term_expiration(expirations, back_date_str):
    """Picks a near-term expiration (15-35 days out) for the short leg of a calendar
    spread -- distinct from and earlier than the macro (back-month) expiration. Returns
    None if nothing suitable exists, since a calendar spread needs two genuinely
    different dates to make sense."""
    current_date = datetime.now()
    min_date = current_date + timedelta(days=15)
    max_date = current_date + timedelta(days=35)
    try:
        back_date = datetime.strptime(back_date_str, "%Y-%m-%d")
    except (ValueError, TypeError):
        return None
    candidates = []
    for date_str in expirations:
        try:
            exp_date = datetime.strptime(date_str, "%Y-%m-%d")
            if min_date <= exp_date <= max_date and exp_date < back_date:
                candidates.append((date_str, exp_date))
        except:
            continue
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[1])
    return candidates[0][0]  # earliest suitable near-term date

def filter_contract_liquidity(df, min_open_interest=500, max_spread_pct=0.15):
    """Drop contracts failing liquidity, quote-sanity, or IV-availability checks.

    Missing/placeholder IV is rejected, never replaced with a fabricated default.
    Crossed quotes (ask < bid) are also rejected as stale/bad data.
    """
    if df.empty:
        return df
    required = {'openInterest', 'bid', 'ask', 'impliedVolatility'}
    if not required.issubset(df.columns):
        return pd.DataFrame(columns=df.columns)
    df = df.copy()
    for col in required:
        df[col] = pd.to_numeric(df[col], errors='coerce')
    mid = (df['bid'] + df['ask']) / 2
    spread_pct = (df['ask'] - df['bid']) / mid.replace(0, pd.NA)
    valid = (
        (df['bid'] > 0) & (df['ask'] >= df['bid']) &
        (df['openInterest'] >= min_open_interest) &
        (spread_pct <= max_spread_pct) &
        (df['impliedVolatility'] > 0.01)
    )
    return df[valid].copy()

def check_volatility_environment(atm_calls):
    """Require usable ATM IV data. No hard 20% IV gate: that biased the old scan
    toward high-IV names and blocked liquid low-vol underlyings without disclosure."""
    if atm_calls.empty or 'impliedVolatility' not in atm_calls.columns:
        return False
    iv = pd.to_numeric(atm_calls['impliedVolatility'], errors='coerce').dropna()
    return bool((iv > 0.01).any())

def prob_finish_above(spot, strike, iv, days_to_exp, div_yield=0.0):
    """Risk-neutral probability the stock finishes above `strike` at expiration, assuming
    lognormal returns (standard Black-Scholes N(d2), risk-free rate treated as 0 for
    simplicity). This is an approximation -- it ignores skew beyond the IV you feed it and
    early assignment -- but it's a meaningful upgrade over a raw payout ratio that ignores
    likelihood entirely.

    div_yield: continuous dividend yield (decimal, e.g. 0.03 for 3%). Matters most for
    higher-yield names -- dividends lower the forward price, so a stock with a real
    dividend yield is systematically MORE likely to finish below a given strike (and less
    likely to finish above) than a div_yield=0 assumption implies. Defaults to 0.0 so
    existing call sites that don't pass it keep behaving exactly as before."""
    if iv <= 0 or days_to_exp <= 0 or spot <= 0 or strike <= 0:
        return 0.5  # neutral fallback if inputs are unusable
    T = days_to_exp / 365.0
    d2 = (math.log(spot / strike) + (-div_yield - 0.5 * iv * iv) * T) / (iv * math.sqrt(T))
    return 0.5 * (1 + math.erf(d2 / math.sqrt(2)))

def bs_call_price(spot, strike, iv, days_to_exp, div_yield=0.0):
    """Black-Scholes theoretical price of a call option (r=0, dividend yield optional).
    Needed for calendar spreads: unlike every other strategy here, a calendar's value at
    the point that matters (the near-month expiration) depends on re-pricing the still-alive
    far-month option, not just looking up the stock's terminal price."""
    if spot <= 0 or strike <= 0 or iv <= 0 or days_to_exp <= 0:
        return max(0.0, spot - strike)  # degenerates to intrinsic value at/after expiration
    T = days_to_exp / 365.0
    fwd = spot * math.exp(-div_yield * T)
    d1 = (math.log(fwd / strike) + 0.5 * iv * iv * T) / (iv * math.sqrt(T))
    d2 = d1 - iv * math.sqrt(T)
    Nd1 = 0.5 * (1 + math.erf(d1 / math.sqrt(2)))
    Nd2 = 0.5 * (1 + math.erf(d2 / math.sqrt(2)))
    return fwd * Nd1 - strike * Nd2

def bs_put_price(spot, strike, iv, days_to_exp, div_yield=0.0):
    """Black-Scholes theoretical price of a put option (r=0, dividend yield optional)."""
    if spot <= 0 or strike <= 0 or iv <= 0 or days_to_exp <= 0:
        return max(0.0, strike - spot)
    T = days_to_exp / 365.0
    fwd = spot * math.exp(-div_yield * T)
    d1 = (math.log(fwd / strike) + 0.5 * iv * iv * T) / (iv * math.sqrt(T))
    d2 = d1 - iv * math.sqrt(T)
    Nd1 = 0.5 * (1 + math.erf(d1 / math.sqrt(2)))
    Nd2 = 0.5 * (1 + math.erf(d2 / math.sqrt(2)))
    return strike * (1 - Nd2) - fwd * (1 - Nd1)

def bs_delta(spot, strike, iv, days_to_exp, option_type, div_yield=0.0):
    """Black-Scholes delta (r=0, same conventions as bs_call_price/bs_put_price above).
    yfinance's option chain has no greeks at all -- no delta, no per-leg IV beyond the
    single `impliedVolatility` column -- so this estimates delta from that same IV rather
    than leaving credit-spread strike selection (which filters by delta) with nothing to
    work with. An estimate from the same model already used everywhere else in this file
    for pricing/probability, not a real exchange-computed greek."""
    if spot <= 0 or strike <= 0 or iv <= 0 or days_to_exp <= 0:
        return None
    T = days_to_exp / 365.0
    fwd = spot * math.exp(-div_yield * T)
    d1 = (math.log(fwd / strike) + 0.5 * iv * iv * T) / (iv * math.sqrt(T))
    Nd1 = 0.5 * (1 + math.erf(d1 / math.sqrt(2)))
    disc = math.exp(-div_yield * T)
    if option_type == "call":
        return disc * Nd1
    else:
        return disc * (Nd1 - 1)

def _as_market_time(now=None):
    """Return an aware datetime in America/New_York."""
    if now is None:
        return datetime.now(MARKET_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=MARKET_TZ)
    return now.astimezone(MARKET_TZ)


def market_status(now=None):
    """Regular-session clock guard (Mon-Fri 09:30-16:00 ET).

    This intentionally does not embed a holiday calendar. On a holiday during
    regular hours, the spot-bar staleness check in scan_single_ticker rejects the
    prior trading day's bar unless stale data was explicitly allowed.
    """
    current = _as_market_time(now)
    minutes = current.hour * 60 + current.minute
    is_open = current.weekday() < 5 and (9 * 60 + 30) <= minutes < (16 * 60)
    reason = "regular session open" if is_open else "outside regular session (Mon-Fri 09:30-16:00 ET)"
    return is_open, reason


def spot_bar_is_stale(spot_date, now=None):
    """True when the latest daily spot bar is not from the current ET date."""
    if not spot_date:
        return True
    try:
        bar_date = datetime.strptime(str(spot_date)[:10], "%Y-%m-%d").date()
    except ValueError:
        return True
    return bar_date < _as_market_time(now).date()


def expected_terminal_payoff(legs, spot, model_iv, days_to_exp, div_yield=0.0):
    """Expected expiration payoff per share under the model distribution.

    legs are (quantity, option_type, strike), quantity signed (+ long, - short).
    For European-style terminal payoff, integrating each leg over the lognormal
    distribution is exactly its Black-Scholes value at model_iv. This replaces the
    old binary prob*max_profit - (1-prob)*max_loss approximation.
    """
    total = 0.0
    for quantity, option_type, strike in legs:
        if option_type == "call":
            total += quantity * bs_call_price(spot, strike, model_iv, days_to_exp, div_yield)
        elif option_type == "put":
            total += quantity * bs_put_price(spot, strike, model_iv, days_to_exp, div_yield)
        else:
            raise ValueError(f"Unknown option_type: {option_type!r}")
    return total


def expected_value(legs, entry_cost, spot, model_iv, days_to_exp, div_yield=0.0, fees=0.0):
    """Model EV per share: expected terminal payoff minus signed entry cost.

    entry_cost is positive for a debit and negative for a credit. Entry quotes in
    the scanner already cross the spread (buy ask / sell bid), so at fair model
    prices EV is approximately the negative spread cost, not phantom edge.
    """
    return expected_terminal_payoff(legs, spot, model_iv, days_to_exp, div_yield) - entry_cost - fees


def leg_iv_model_value(legs, spot, days_to_exp, div_yield=0.0):
    """Skew-aware model value using each leg's own implied volatility.

    legs are (quantity, option_type, strike, iv). Valuing a vertical at one flat
    average IV manufactures edge under normal put skew: the lower-strike short put
    carries higher IV than the long put, so flattening overvalues the spread.
    Pricing each leg at its own IV is market-consistent -- if both quotes sit at
    leg-IV fair value, model value equals fair debit and EV after crossing the
    bid/ask spread is the negative spread cost, not phantom profit.
    """
    total = 0.0
    for quantity, option_type, strike, iv in legs:
        if iv is None or iv <= 0:
            raise ValueError("Leg-IV valuation requires positive IV for every leg")
        if option_type == "call":
            total += quantity * bs_call_price(spot, strike, iv, days_to_exp, div_yield)
        elif option_type == "put":
            total += quantity * bs_put_price(spot, strike, iv, days_to_exp, div_yield)
        else:
            raise ValueError(f"Unknown option_type: {option_type!r}")
    return total


def interpolate_iv_for_strike(strike, iv_points):
    """Interpolate IV at `strike` from (strike, iv) points in log-strike space.

    Clamps outside the quoted range rather than extrapolating skew. Used for the
    breakeven probability so probability and valuation read the same skew curve.
    """
    points = sorted((float(k), float(iv)) for k, iv in iv_points if k > 0 and iv and iv > 0)
    if not points:
        raise ValueError("IV interpolation requires at least one positive point")
    if strike <= points[0][0]:
        return points[0][1]
    if strike >= points[-1][0]:
        return points[-1][1]
    for (k1, iv1), (k2, iv2) in zip(points, points[1:]):
        if k1 <= strike <= k2:
            if k1 == k2:
                return iv1
            weight = (math.log(strike) - math.log(k1)) / (math.log(k2) - math.log(k1))
            return iv1 + weight * (iv2 - iv1)
    return points[-1][1]


def debit_vertical_metrics(option_type, long_leg, short_leg, net_debit, spot,
                           days_to_exp, div_yield=0.0):
    """Skew-aware EV and risk-neutral profit probability for a debit vertical.

    EV = leg-IV model value - entry debit (entry already crosses the spread:
    buy ask / sell bid). Probability uses IV interpolated to the breakeven
    strike from the two legs' IVs, so both numbers read the same skew curve.
    Probability is risk-neutral, not a real-world forecast.
    """
    if option_type not in ("call", "put"):
        raise ValueError(f"Unknown option_type: {option_type!r}")
    long_strike = float(long_leg['strike'])
    short_strike = float(short_leg['strike'])
    long_iv = float(long_leg['impliedVolatility'])
    short_iv = float(short_leg['impliedVolatility'])
    model_value = leg_iv_model_value(
        [(1, option_type, long_strike, long_iv),
         (-1, option_type, short_strike, short_iv)],
        spot, days_to_exp, div_yield,
    )
    if option_type == "call":
        breakeven = long_strike + net_debit
    else:
        breakeven = long_strike - net_debit
    breakeven_iv = interpolate_iv_for_strike(
        breakeven, [(long_strike, long_iv), (short_strike, short_iv)]
    )
    p_above = prob_finish_above(spot, breakeven, breakeven_iv, days_to_exp, div_yield)
    prob_profit = p_above if option_type == "call" else 1 - p_above
    return {
        "model_value": model_value,
        "ev": model_value - net_debit,
        "breakeven": breakeven,
        "breakeven_iv": breakeven_iv,
        "prob_profit": min(1.0, max(0.0, prob_profit)),
        "model_iv": (long_iv + short_iv) / 2,
    }


def expected_calendar_ev(spot, strike, near_iv, back_iv, near_days, remaining_days,
                         entry_cost, div_yield=0.0, grid_points=801):
    """EV of a long call calendar by integrating value at near expiration.

    The near-expiration stock price is integrated over the lognormal distribution
    implied by near_iv; the surviving far leg is repriced with back_iv. This is a
    model estimate, still experimental and disabled in the paper phase.
    """
    if spot <= 0 or strike <= 0 or near_iv <= 0 or back_iv <= 0 or near_days <= 0 or remaining_days <= 0:
        raise ValueError("Calendar EV requires positive spot/strike/IV and positive tenors")
    T = near_days / 365.0
    mu = math.log(spot) + (-div_yield - 0.5 * near_iv * near_iv) * T
    sigma = near_iv * math.sqrt(T)
    normal = NormalDist()
    total = 0.0
    for i in range(grid_points):
        z = normal.inv_cdf((i + 0.5) / grid_points)
        terminal_spot = math.exp(mu + sigma * z)
        value = (bs_call_price(terminal_spot, strike, back_iv, remaining_days, div_yield)
                 - max(0.0, terminal_spot - strike))
        total += value
    return (total / grid_points) - entry_cost


def estimate_spread_haircut(net_cost, *legs):
    """Estimates round-trip bid/ask friction as a fraction of net cost, from each leg's
    OWN currently-quoted spread width (ask - bid). Used to make 'exit price for target
    profit' realistic: the Black-Scholes theoretical/fair value at some future spot price
    isn't what you'll actually receive when you sell to close -- you cross the spread
    again on the way out, same as you did getting in. This assumes today's quoted spread
    % is a reasonable proxy for the spread at exit -- a real approximation, since spreads
    can widen between now and then (often exactly when you most want to exit, in a fast
    move). Capped at 50% as a sanity guard against a bad/stale quote blowing this up."""
    total_leg_spread = sum(max(0.0, leg.get('ask', 0) - leg.get('bid', 0)) for leg in legs)
    if net_cost <= 0:
        return 0.0
    return min(0.5, total_leg_spread / net_cost)


def clamped_target_for_exit(target_value, spread_haircut, max_achievable_value):
    """Applies the spread-haircut adjustment to a profit target (dividing by
    1 - spread_haircut/2 to inflate it), then clamps the result below the position's own
    maximum achievable BS-repriced value. Needed because that division has no ceiling:
    at the haircut's 50% cap it ALWAYS inflates target_value by >33%, which is
    mathematically guaranteed to exceed a capped position's max value whenever
    target_value is already within ~75% of that max -- true of every 80%-of-target exit
    calc by construction (target_value = cost + 0.8*max_profit is always >= 80% of the
    cap). Confirmed live 2026-08-19: a cheap, deep-ITM META put vertical ($1.55 net debit,
    $5 wide) had a combined leg spread wide enough to hit the 50% haircut cap, inflating
    the exit target past the vertical's own $5 ceiling -- an unreachable target that made
    exit_price_for_target's bisection search collapse to its outer search boundary
    (spot*0.3) instead of finding a real root, reporting a nonsense $163 'exit price'.
    Clamping to 99% of the max leaves the solver a real root to converge to."""
    adjusted = target_value / (1 - spread_haircut / 2)
    return min(adjusted, max_achievable_value * 0.99)


def exit_price_caveat(exit_price, spot, threshold=0.12):
    """Exit-price targets are computed assuming TODAY's full time-to-expiration stays
    constant (repricing 'if this move happened right now'). With a lot of time still
    left on a trade, hitting a big fraction of max profit purely from intrinsic value
    can require an unrealistically large move -- time value hasn't decayed yet, so the
    position hasn't 'matured' toward its expiration payoff. In practice the same dollar
    target is usually reached with a smaller move as expiration approaches, since decay
    does part of the work. Flag it plainly rather than silently showing a number that
    implies you need a much bigger move than you probably actually will."""
    if spot <= 0:
        return ""
    move_pct = abs(exit_price - spot) / spot
    if move_pct >= threshold:
        return f" [NOTE: {move_pct*100:.0f}% move assumes flat time value -- real move needed is likely smaller as expiration nears]"
    return ""


def stop_loss_caveat():
    """Same flat-time-value simplification as exit_price_caveat, applied to the stop
    side: the stop trigger will likely arrive at a SMALLER/sooner move than stated,
    since theta keeps eroding value the whole time the position is open, not just at
    the moment of the hypothetical move."""
    return " [NOTE: assumes flat time value -- real trigger likely arrives sooner/smaller]"


def exit_price_for_target(direction, valuation_fn, spot, target_value, search_mult=(0.3, 3.0)):
    """Finds the stock price at which a position's BS-repriced value (using TODAY's days-
    to-expiration and IV -- i.e. 'if this move happened right now') would equal
    target_value. Used to answer 'what price should I watch for to capture 80% of my
    target profit', not just the breakeven/max-profit endpoints. `direction` is 'up' if
    valuation_fn is increasing in stock price (long calls, bull verticals, straddle upside
    leg) or 'down' if decreasing (long puts, bear verticals). This is a simplification --
    real theta decay between now and exit means the actual required move is usually a bit
    smaller than this implies, since less time value survives at exit than a same-day
    re-pricing assumes."""
    lo, hi = spot * search_mult[0], spot * search_mult[1]
    for _ in range(60):
        mid = (lo + hi) / 2
        v = valuation_fn(mid)
        if direction == "up":
            if v < target_value:
                lo = mid
            else:
                hi = mid
        else:
            if v < target_value:
                hi = mid
            else:
                lo = mid
    return (lo + hi) / 2


def compute_rsi(closes, period=14):
    """Standard Wilder's-smoothing RSI (the conventional calculation most charting
    platforms use, not a plain moving average of gains/losses). Returns a pandas Series
    aligned to `closes`; the first `period` values will be NaN."""
    delta = closes.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, 1e-10)
    return 100 - (100 / (1 + rs))


def find_swing_lows(closes, window=5):
    """A point counts as a swing low if it's the lowest close within `window` trading
    days on EITHER side of it. Returns [(index_position, date, price), ...]."""
    lows = []
    for i in range(window, len(closes) - window):
        segment = closes.iloc[i - window: i + window + 1]
        if closes.iloc[i] == segment.min():
            lows.append((i, closes.index[i], closes.iloc[i]))
    return lows


def find_swing_highs(closes, window=5):
    """Mirror of find_swing_lows, for bearish divergence detection."""
    highs = []
    for i in range(window, len(closes) - window):
        segment = closes.iloc[i - window: i + window + 1]
        if closes.iloc[i] == segment.max():
            highs.append((i, closes.index[i], closes.iloc[i]))
    return highs


def detect_rsi_divergence(price_history, direction, rsi_period=14, swing_window=5, min_days_apart=15):
    """Looks for a classic RSI structural divergence on the DAILY chart.
    direction='bullish': price makes a LOWER low while RSI at that low is HIGHER than at
    the prior swing low -- momentum is fading even as price keeps falling.
    direction='bearish': mirror image -- price makes a HIGHER high while RSI is LOWER.

    Deliberately requires the two swing points to be at least `min_days_apart` trading
    days apart (~3 weeks default) -- per the Algo-Aware Strategy Framework, multi-week
    divergences are hard for short-term algorithmic liquidity sweeps to fake, since they
    require genuine multi-session momentum decay, not just a wick.

    IMPORTANT: this is a conviction-raiser, not a standalone trigger. Divergences have a
    real false-signal rate in the technical-analysis literature -- price can diverge
    from RSI and then keep making new lows/highs anyway. Validated with synthetic tests
    (both a genuine divergence case and a plain-continuing-trend negative case) before
    being wired into the scanner.

    Returns None if no qualifying divergence is found, otherwise a dict describing it."""
    closes = price_history['Close']
    if len(closes) < rsi_period + swing_window * 2 + min_days_apart:
        return None
    rsi = compute_rsi(closes, period=rsi_period)
    swing_points = find_swing_lows(closes, window=swing_window) if direction == "bullish" else find_swing_highs(closes, window=swing_window)
    if len(swing_points) < 2:
        return None
    recent_idx, recent_date, recent_price = swing_points[-1]
    if pd.isna(rsi.iloc[recent_idx]):
        return None
    for idx, date, price in reversed(swing_points[:-1]):
        if recent_idx - idx < min_days_apart:
            continue
        if pd.isna(rsi.iloc[idx]):
            continue
        is_divergent = (
            (recent_price < price and rsi.iloc[recent_idx] > rsi.iloc[idx]) if direction == "bullish"
            else (recent_price > price and rsi.iloc[recent_idx] < rsi.iloc[idx])
        )
        if is_divergent:
            return {
                "direction": direction,
                "prior_date": str(date.date()) if hasattr(date, 'date') else str(date),
                "prior_price": round(float(price), 2), "prior_rsi": round(float(rsi.iloc[idx]), 1),
                "recent_date": str(recent_date.date()) if hasattr(recent_date, 'date') else str(recent_date),
                "recent_price": round(float(recent_price), 2), "recent_rsi": round(float(rsi.iloc[recent_idx]), 1),
                "days_apart": int(recent_idx - idx),
            }
        break  # only compare against the nearest qualifying prior swing point, not an exhaustive search
    return None


def expected_move(spot, iv, days_to_exp):
    """Standard 1-standard-deviation expected price move by expiration, from IV. Used as
    a representative 'typical move' size for straddle/strangle payoff estimates, since
    those structures don't have a natural max-profit cap the way verticals/butterflies do."""
    if spot <= 0 or iv <= 0 or days_to_exp <= 0:
        return 0.0
    return spot * iv * math.sqrt(days_to_exp / 365.0)

def straddle_payoff_at_price(price, strike):
    """Payoff of a long straddle (long call + long put, same strike) at a given
    terminal price, before subtracting cost. Equivalent to |price - strike|."""
    return max(0.0, price - strike) + max(0.0, strike - price)

def strangle_payoff_at_price(price, call_strike, put_strike):
    """Payoff of a long strangle (long OTM call + long OTM put, different strikes) at a
    given terminal price, before subtracting cost."""
    return max(0.0, price - call_strike) + max(0.0, put_strike - price)

MAX_PLAUSIBLE_DIVIDEND_YIELD = 0.25  # 25%; above this, treat Yahoo data as bad.


def normalize_dividend_yield(value):
    """Convert Yahoo/yfinance ``dividendYield`` to a decimal yield.

    Yahoo reports this field in percentage points: 0.47 means 0.47%, 0.85 means
    0.85%, 1.0 means 1.0%, and 3.2 means 3.2%. It must therefore always be
    divided by 100. Missing, zero, negative, non-finite, boolean, or implausibly
    large values return 0.0 so a bad quote cannot silently distort the forward
    price used by the probability/EV model.
    """
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        percentage_points = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(percentage_points) or percentage_points <= 0:
        return 0.0
    decimal_yield = percentage_points / 100.0
    if decimal_yield > MAX_PLAUSIBLE_DIVIDEND_YIELD:
        return 0.0
    return decimal_yield


@lru_cache(maxsize=256)
def get_dividend_yield(ticker):
    """Best-effort continuous dividend yield lookup (decimal, e.g. 0.032 for 3.2%). Feeds
    the dividend adjustment in prob_finish_above/bs_call_price/bs_put_price -- without
    this, probability-of-profit was systematically overstating call profitability and
    understating put profitability on dividend payers like PEP, since dividends lower the
    forward price. Cached per-ticker per-run since it doesn't change intraday. Returns 0.0
    (i.e. falls back to old no-dividend behavior) if the lookup fails for any reason --
    never blocks a scan over this."""
    try:
        info = yf.Ticker(ticker).info or {}
        return normalize_dividend_yield(info.get("dividendYield"))
    except Exception:
        return 0.0


@lru_cache(maxsize=256)
def get_next_earnings_date(ticker):
    """Best-effort: next earnings date for this ticker (or None). Used to decide whether
    a trade's expiration spans an earnings event, so the jump-aware probability model
    below kicks in. Returns None on any failure -- caller falls back to plain lognormal."""
    try:
        edates = yf.Ticker(ticker).get_earnings_dates(limit=8)
        if edates is None or edates.empty:
            return None
        now = pd.Timestamp.now()
        idx = edates.index
        idx_naive = idx.tz_localize(None) if getattr(idx, "tz", None) is not None else idx
        future = sorted([d for d in idx_naive if d >= now])
        return future[0] if future else None
    except Exception:
        return None


@lru_cache(maxsize=256)
def get_historical_earnings_returns(ticker, lookback=8):
    """Best-effort: this ticker's own actual single-day return on each of its last
    `lookback` PAST earnings dates (close-to-close across the reaction day), pulled from
    yfinance's earnings calendar + price history. This is the empirical distribution fed
    into the jump-aware probability model -- built from what THIS stock has actually done
    on earnings day historically, not a theoretical/generic assumption. Returns () (empty
    tuple, for lru_cache hashability) if the lookup fails for any reason."""
    try:
        edates = yf.Ticker(ticker).get_earnings_dates(limit=lookback + 6)
        if edates is None or edates.empty:
            return ()
        hist = yf.Ticker(ticker).history(period="3y")["Close"]
        if hist.empty:
            return ()
        hist_idx = hist.index.tz_localize(None) if getattr(hist.index, "tz", None) is not None else hist.index
        now = pd.Timestamp.now()
        e_idx = edates.index.tz_localize(None) if getattr(edates.index, "tz", None) is not None else edates.index
        past_dates = sorted([d for d in e_idx if d < now], reverse=True)[:lookback]
        returns = []
        for ed in past_dates:
            after = hist_idx[hist_idx >= ed]
            before = hist_idx[hist_idx < ed]
            if len(after) == 0 or len(before) == 0:
                continue
            price_after = float(hist.loc[after[0]])
            price_before = float(hist.loc[before[-1]])
            if price_before > 0:
                returns.append((price_after / price_before) - 1)
        return tuple(returns)
    except Exception:
        return ()


def prob_finish_above_jump_aware(spot, strike, quiet_vol, days_to_exp, earnings_returns, div_yield=0.0, n_sims=4000):
    """Monte Carlo probability of finishing above `strike`, modeling terminal price as
    ORDINARY lognormal diffusion over the non-earnings days (quiet_vol -- pass the
    winsorized realized vol here, i.e. the stock's normal-day behavior, NOT current
    option IV) PLUS one bootstrap draw from the ticker's own historical earnings-day
    returns for the single earnings-day jump. Deliberately avoids current market IV
    entirely for this calculation: IV blends the market's earnings expectation with
    everything else in a way that's hard to decompose cleanly without double-counting.
    Trade-off: this assumes the past distribution of this ticker's earnings surprises is
    a reasonable guide to the next one -- a real assumption with real limits (small
    sample, regime changes, etc.), not a guarantee. Returns None if earnings_returns is
    empty or inputs are unusable -- caller should fall back to prob_finish_above."""
    if not earnings_returns or quiet_vol <= 0 or days_to_exp <= 0 or spot <= 0 or strike <= 0:
        return None
    diffusion_days = max(days_to_exp - 1, 0)  # one day "spent" on the jump itself
    T_diff = diffusion_days / 365.0
    sd = quiet_vol * math.sqrt(T_diff) if T_diff > 0 else 0.0
    mu = (-div_yield - 0.5 * quiet_vol * quiet_vol) * T_diff
    count_above = 0
    for _ in range(n_sims):
        diffusion_log_ret = random.gauss(mu, sd) if sd > 0 else mu
        jump_ret = random.choice(earnings_returns)
        jump_log_ret = math.log(max(1e-6, 1 + jump_ret))
        terminal = spot * math.exp(diffusion_log_ret + jump_log_ret)
        if terminal > strike:
            count_above += 1
    return count_above / n_sims


def detect_regime(ticker, current_iv, price_history=None):
    """Classifies a ticker's regime using only free data:
    - trend: 'bullish' / 'bearish' / 'neutral', from price vs. 20/50-day SMAs and whether
      the 20-day SMA is rising or falling
    - iv_regime: 'rich' / 'cheap' / 'fair' / 'unknown', from current IV vs. realized
      volatility computed from recent price history. This sidesteps the need for paid
      historical IV/IV-rank data entirely -- it only needs the CURRENT option IV (which
      we already pull from Tradier) and historical STOCK prices (free via yfinance).
    Returns None if there isn't enough price history to classify confidently.
    `price_history` can be injected for testing; otherwise pulled live via yfinance."""
    if price_history is None:
        price_history = yf.Ticker(ticker).history(period="4mo")
    if price_history is None or len(price_history) < 55:
        return None

    closes = price_history['Close']
    current_price = closes.iloc[-1]
    sma20_series = closes.rolling(20).mean()
    sma20 = sma20_series.iloc[-1]
    sma20_prior = sma20_series.iloc[-6]  # ~1 trading week earlier, for slope direction
    sma50 = closes.rolling(50).mean().iloc[-1]
    sma20_rising = sma20 > sma20_prior

    if current_price > sma20 > sma50 and sma20_rising:
        trend = "bullish"
    elif current_price < sma20 < sma50 and not sma20_rising:
        trend = "bearish"
    else:
        trend = "neutral"

    daily_returns = closes.pct_change().dropna().iloc[-21:]  # ~last 20 trading days
    realized_vol_raw = daily_returns.std() * math.sqrt(252) if len(daily_returns) >= 5 else None

    # WINSORIZE before computing the realized-vol used for classification. A single
    # earnings-gap day (or any other one-off shock) can dominate a 20-day std-dev
    # calculation -- one 5-6% day contributes roughly as much variance as ~50 normal
    # 0.8% days for a low-beta name. Cap any return more than ~3 MADs from the median
    # at that boundary (don't drop it -- just stop it from dominating), then compute
    # realized vol on the capped series. 1.4826x scales MAD to be comparable to a
    # standard deviation for normally-distributed data.
    realized_vol = realized_vol_raw
    capped_returns_count = 0
    if realized_vol_raw is not None and len(daily_returns) >= 5:
        median_ret = daily_returns.median()
        mad = (daily_returns - median_ret).abs().median()
        if mad > 0:
            cap = 3 * mad * 1.4826
            lower, upper = median_ret - cap, median_ret + cap
            winsorized_returns = daily_returns.clip(lower=lower, upper=upper)
            capped_returns_count = int((daily_returns != winsorized_returns).sum())
            realized_vol = winsorized_returns.std() * math.sqrt(252)

    # Best-effort: does the ~20-trading-day realized-vol lookback window span a recent
    # earnings date? Even after winsorizing, this is worth surfacing/logging so a
    # "cheap" classification right after earnings can be reviewed with that context.
    # yfinance's earnings-date lookup can be flaky/rate-limited, so this must never
    # break the scan if it fails -- earnings_in_window just stays None (unknown).
    earnings_in_window = None
    try:
        edates = yf.Ticker(ticker).get_earnings_dates(limit=8)
        if edates is not None and len(edates) > 0 and len(daily_returns) > 0:
            window_start = daily_returns.index.min()
            window_end = closes.index.max()
            edates_idx = edates.index
            if getattr(edates_idx, "tz", None) is not None:
                edates_idx = edates_idx.tz_localize(None)
            ws = window_start.tz_localize(None) if getattr(window_start, "tz", None) is not None else window_start
            we = window_end.tz_localize(None) if getattr(window_end, "tz", None) is not None else window_end
            earnings_in_window = bool(((edates_idx >= ws) & (edates_idx <= we)).any())
    except Exception:
        earnings_in_window = None  # best-effort only -- never fail the scan over this

    iv_rv_ratio = None
    if realized_vol and realized_vol > 0 and current_iv and current_iv > 0:
        iv_rv_ratio = current_iv / realized_vol
        if iv_rv_ratio >= 1.3:
            iv_regime = "rich"    # options pricier than recent actual movement justifies
        elif iv_rv_ratio <= 0.8:
            iv_regime = "cheap"   # options cheaper than recent actual movement -- premium looks underpriced
        else:
            iv_regime = "fair"
    else:
        iv_regime = "unknown"

    # Best-effort structural RSI divergence check, matching the regime's own trend
    # direction -- a bullish trend gets checked for bullish divergence (confirms fading
    # downside momentum before the current up-move), bearish gets bearish divergence.
    # Never fails the scan over this; None if no qualifying divergence or on any error.
    rsi_divergence = None
    try:
        if trend in ("bullish", "bearish"):
            rsi_divergence = detect_rsi_divergence(price_history, direction=trend)
    except Exception:
        rsi_divergence = None

    return {
        "trend": trend, "iv_regime": iv_regime, "iv_rv_ratio": iv_rv_ratio,
        "realized_vol": realized_vol, "realized_vol_raw": realized_vol_raw,
        "capped_returns_count": capped_returns_count, "earnings_in_window": earnings_in_window,
        "current_price": current_price, "sma20": sma20, "sma50": sma50,
        "rsi_divergence": rsi_divergence,
    }

def _yf_retry(fn, max_retries=3, base_delay=2.0):
    """Runs fn() with retry-with-backoff, but ONLY for rate-limit errors -- yfinance
    routes Yahoo's HTTP 429 through as a plain Exception with 'Too Many Requests' (or
    'Rate limit') in the message, not a distinct exception type, so that's the only
    reliable way to detect it here. Any other exception (bad ticker, no data, network
    blip) re-raises immediately -- retrying those would just waste time on a failure
    that backoff can't fix. Needed because scanning 200+ tickers through a 15-thread
    pool, each doing several yfinance calls, throws a burst of requests at Yahoo well
    above what a single IP can sustain -- confirmed live 2026-08-19, dozens of tickers
    silently dropped from a scan to 'Too Many Requests' errors. Exponential backoff
    (2s, 4s, 8s) plus jitter (so 15 threads don't all retry in lockstep and re-trigger
    the same limit) gives Yahoo's short-lived throttle window a chance to clear."""
    last_exc = None
    for attempt in range(max_retries):
        try:
            return fn()
        except Exception as e:
            last_exc = e
            msg = str(e).lower()
            if "too many requests" not in msg and "rate limit" not in msg and "429" not in msg:
                raise
            if attempt < max_retries - 1:
                time.sleep(base_delay * (2 ** attempt) + random.uniform(0, 1))
    raise last_exc

def get_tradier_quote(symbol, headers=None):
    """Returns {'last': float, 'average_volume': float, 'symbol': str} via yfinance.
    Name kept as `get_tradier_quote` (and `headers` kept as a no-op param) so every
    existing call site across this file didn't need touching when the data source
    changed -- there is no Tradier/Schwab involved here anymore, both required either a
    funded brokerage account or a browser re-login every 7 days, and got dropped for it."""
    try:
        tk = yf.Ticker(symbol)
        hist = _yf_retry(lambda: tk.history(period="5d"))
        if hist.empty or 'Close' not in hist or hist['Close'].dropna().empty:
            return None
        last = float(hist['Close'].dropna().iloc[-1])
        avg_vol = float(hist['Volume'].dropna().mean()) if 'Volume' in hist and not hist['Volume'].dropna().empty else 0.0
        return {'last': last, 'average_volume': avg_vol, 'symbol': symbol}
    except Exception:
        return None

def get_tradier_chain(symbol, expiration, headers=None):
    """Returns a flat list of option dicts (same shape this file has always parsed:
    strike/option_type/bid/ask/open_interest/greeks{mid_iv,delta}) for one expiration,
    via yfinance. yfinance has no greeks -- delta is estimated with bs_delta() from the
    chain's own impliedVolatility, spot, and days-to-expiration (see bs_delta docstring)."""
    try:
        tk = yf.Ticker(symbol)
        chain = _yf_retry(lambda: tk.option_chain(expiration))
    except Exception:
        return []
    try:
        hist = _yf_retry(lambda: tk.history(period="5d"))
        spot = float(hist['Close'].dropna().iloc[-1]) if not hist.empty and not hist['Close'].dropna().empty else None
    except Exception:
        spot = None
    days_to_exp = (datetime.strptime(expiration, "%Y-%m-%d") - datetime.now()).days
    div_yield = get_dividend_yield(symbol)
    options = []
    for df, opt_type in ((chain.calls, "call"), (chain.puts, "put")):
        for _, row in df.iterrows():
            iv = row.get('impliedVolatility') or 0
            # yfinance returns a near-zero placeholder (commonly ~0.00001) instead of a
            # real IV for contracts it couldn't back out a fresh value for -- still
            # technically truthy/nonzero, so it silently slips past every downstream
            # Missing IV can appear as 0/None or a near-zero placeholder. Fed into
            # Black-Scholes as-is, near-zero IV collapses the option to intrinsic value
            # and breaks exit-price searches. Treat anything below 1% as unavailable;
            # the scanner rejects those contracts instead of fabricating a default IV.
            if iv < 0.01:
                iv = None
            delta = None
            if spot and iv and days_to_exp > 0:
                try:
                    delta = bs_delta(spot, row['strike'], iv, days_to_exp, opt_type, div_yield)
                except Exception:
                    delta = None
            options.append({
                'strike': row.get('strike'),
                'option_type': opt_type,
                'bid': row.get('bid') or 0,
                'ask': row.get('ask') or 0,
                'open_interest': row.get('openInterest') or 0,
                'greeks': {'mid_iv': iv, 'delta': delta},
            })
    return options

def get_yfinance_expirations(symbol):
    """Returns the sorted list of expiration date strings ('YYYY-MM-DD') yfinance has
    for this ticker."""
    try:
        return sorted(_yf_retry(lambda: yf.Ticker(symbol).options))
    except Exception:
        return []

def track_live_portfolio():
    try:
        portfolio = load_portfolio()
    except PortfolioLoadError as e:
        return f"\n[!] {e}"
    if not portfolio: return f"\n[!] Configuration file '{PORTFOLIO_FILE}' not found or is empty."
    headers = {}  # no-op, kept only because get_tradier_quote/get_tradier_chain still take it positionally
    report = "\n" + "═"*60 + "\n          LIVE OPTIONS PORTFOLIO RISK TRACKER\n" + "═"*60 + "\n"
    if portfolio.get("butterfly_spreads"):
        report += "─── ACTIVE BUTTERFLY SPREADS ───\n"
        for bfly in portfolio["butterfly_spreads"]:
            try:
                tk = bfly["ticker"]
                quote = get_tradier_quote(tk, headers)
                if not quote:
                    report += f" [!] {tk}: no quote returned\n\n"
                    continue
                spot = quote.get('last') or 0
                calls = [o for o in get_tradier_chain(tk, bfly["expiration"], headers) if o.get('option_type') == 'call']
                low_rows = [o for o in calls if o.get('strike') == bfly['long_low_strike']]
                mid_rows = [o for o in calls if o.get('strike') == bfly['short_mid_strike']]
                high_rows = [o for o in calls if o.get('strike') == bfly['long_high_strike']]
                if not (low_rows and mid_rows and high_rows):
                    report += f" [!] {tk}: couldn't find one or more strikes in the {bfly['expiration']} chain\n\n"
                    continue
                p_low = ((low_rows[0].get('bid') or 0) + (low_rows[0].get('ask') or 0)) / 2
                p_mid = ((mid_rows[0].get('bid') or 0) + (mid_rows[0].get('ask') or 0)) / 2
                p_high = ((high_rows[0].get('bid') or 0) + (high_rows[0].get('ask') or 0)) / 2
                current_value = p_low + p_high - (2 * p_mid)
                pnl = (current_value - bfly["entry_debit"]) * 100 * bfly["contracts"]
                dist_from_pin = abs(spot - bfly["short_mid_strike"])
                report += f" [{tk.upper()}] Spot: ${spot:.2f} | Exp: {bfly['expiration']}\n   * Net Premium: Entry: ${bfly['entry_debit']:.2f} | Current Mid: ${current_value:.2f}\n   * Position PnL: ${pnl:+.2f} | Distance to Pin: ${dist_from_pin:.2f}\n\n"
            except Exception as e:
                report += f" [!] {bfly.get('ticker', '?')}: {e}\n\n"
    if portfolio.get("bullish_debit_spreads"):
        report += "─── ACTIVE BULLISH DEBIT SPREADS ───\n"
        for spread in portfolio["bullish_debit_spreads"]:
            try:
                tk = spread["ticker"]
                quote = get_tradier_quote(tk, headers)
                if not quote:
                    report += f" [!] {tk}: no quote returned\n\n"
                    continue
                spot = quote.get('last') or 0
                calls = [o for o in get_tradier_chain(tk, spread["expiration"], headers) if o.get('option_type') == 'call']
                long_rows = [o for o in calls if o.get('strike') == spread['long_strike']]
                short_rows = [o for o in calls if o.get('strike') == spread['short_strike']]
                if not (long_rows and short_rows):
                    report += f" [!] {tk}: couldn't find one or more strikes in the {spread['expiration']} chain\n\n"
                    continue
                p_long = ((long_rows[0].get('bid') or 0) + (long_rows[0].get('ask') or 0)) / 2
                p_short = ((short_rows[0].get('bid') or 0) + (short_rows[0].get('ask') or 0)) / 2
                current_value = p_long - p_short
                pnl = (current_value - spread["entry_debit"]) * 100 * spread["contracts"]
                report += f" [{tk.upper()}] Spot: ${spot:.2f} | Exp: {spread['expiration']}\n   * Structure: +${spread['long_strike']}C / -${spread['short_strike']}C\n   * Net Premium: Entry: ${spread['entry_debit']:.2f} | Current Mid: ${current_value:.2f}\n   * Position PnL: ${pnl:+.2f}\n\n"
            except Exception as e:
                report += f" [!] {spread.get('ticker', '?')}: {e}\n\n"
    return report

def get_portfolio_status():
    """Structured version of the portfolio data (same Tradier calls as track_live_portfolio,
    kept separate so that function stays untouched and proven-working). Returns a list of
    position dicts, each either containing full computed stats or an 'error' key."""
    try:
        portfolio = load_portfolio()
    except PortfolioLoadError as e:
        return {"error": str(e)}
    if not portfolio:
        return {"error": f"Configuration file '{PORTFOLIO_FILE}' not found or is empty."}
    headers = {}  # no-op, kept only because get_tradier_quote/get_tradier_chain still take it positionally
    positions = []

    for bfly in portfolio.get("butterfly_spreads", []):
        tk = bfly.get("ticker", "?")
        try:
            quote = get_tradier_quote(tk, headers)
            if not quote:
                positions.append({"ticker": tk, "type": "Butterfly Pin", "error": "no quote returned"})
                continue
            spot = quote.get('last') or 0
            calls = [o for o in get_tradier_chain(tk, bfly["expiration"], headers) if o.get('option_type') == 'call']
            low_rows = [o for o in calls if o.get('strike') == bfly['long_low_strike']]
            mid_rows = [o for o in calls if o.get('strike') == bfly['short_mid_strike']]
            high_rows = [o for o in calls if o.get('strike') == bfly['long_high_strike']]
            if not (low_rows and mid_rows and high_rows):
                positions.append({"ticker": tk, "type": "Butterfly Pin", "error": f"couldn't find one or more strikes in the {bfly['expiration']} chain"})
                continue
            p_low = ((low_rows[0].get('bid') or 0) + (low_rows[0].get('ask') or 0)) / 2
            p_mid = ((mid_rows[0].get('bid') or 0) + (mid_rows[0].get('ask') or 0)) / 2
            p_high = ((high_rows[0].get('bid') or 0) + (high_rows[0].get('ask') or 0)) / 2
            current_value = p_low + p_high - (2 * p_mid)
            pnl = (current_value - bfly["entry_debit"]) * 100 * bfly["contracts"]
            dist_from_pin = abs(spot - bfly["short_mid_strike"])
            days_to_exp = (datetime.strptime(bfly["expiration"], "%Y-%m-%d") - datetime.now()).days
            wing_width = bfly["short_mid_strike"] - bfly["long_low_strike"]
            max_profit_per_share = wing_width - bfly["entry_debit"]
            max_profit_total = max_profit_per_share * 100 * bfly["contracts"]
            profit_captured_pct = (pnl / max_profit_total * 100) if max_profit_total > 0 else None
            positions.append({
                "ticker": tk, "type": "Butterfly Pin", "spot": spot, "expiration": bfly["expiration"],
                "days_to_exp": days_to_exp, "entry_debit": bfly["entry_debit"], "current_value": current_value,
                "pnl": pnl, "contracts": bfly["contracts"], "dist_from_pin": dist_from_pin,
                "pin_strike": bfly["short_mid_strike"], "wing_width": wing_width,
                "low_strike": bfly["long_low_strike"], "high_strike": bfly["long_high_strike"],
                "max_profit_total": max_profit_total, "profit_captured_pct": profit_captured_pct,
            })
        except Exception as e:
            positions.append({"ticker": tk, "type": "Butterfly Pin", "error": str(e)})

    for spread in portfolio.get("bullish_debit_spreads", []):
        tk = spread.get("ticker", "?")
        try:
            quote = get_tradier_quote(tk, headers)
            if not quote:
                positions.append({"ticker": tk, "type": "Debit Vertical", "error": "no quote returned"})
                continue
            spot = quote.get('last') or 0
            calls = [o for o in get_tradier_chain(tk, spread["expiration"], headers) if o.get('option_type') == 'call']
            long_rows = [o for o in calls if o.get('strike') == spread['long_strike']]
            short_rows = [o for o in calls if o.get('strike') == spread['short_strike']]
            if not (long_rows and short_rows):
                positions.append({"ticker": tk, "type": "Debit Vertical", "error": f"couldn't find one or more strikes in the {spread['expiration']} chain"})
                continue
            p_long = ((long_rows[0].get('bid') or 0) + (long_rows[0].get('ask') or 0)) / 2
            p_short = ((short_rows[0].get('bid') or 0) + (short_rows[0].get('ask') or 0)) / 2
            current_value = p_long - p_short
            pnl = (current_value - spread["entry_debit"]) * 100 * spread["contracts"]
            days_to_exp = (datetime.strptime(spread["expiration"], "%Y-%m-%d") - datetime.now()).days
            breakeven = spread["long_strike"] + spread["entry_debit"]
            max_value = spread["short_strike"] - spread["long_strike"]
            max_profit_per_share = max_value - spread["entry_debit"]
            max_profit_total = max_profit_per_share * 100 * spread["contracts"]
            profit_captured_pct = (pnl / max_profit_total * 100) if max_profit_total > 0 else None
            positions.append({
                "ticker": tk, "type": "Debit Vertical", "spot": spot, "expiration": spread["expiration"],
                "days_to_exp": days_to_exp, "entry_debit": spread["entry_debit"], "current_value": current_value,
                "pnl": pnl, "contracts": spread["contracts"], "breakeven": breakeven,
                "long_strike": spread["long_strike"], "short_strike": spread["short_strike"],
                "max_profit_total": max_profit_total, "profit_captured_pct": profit_captured_pct,
            })
        except Exception as e:
            positions.append({"ticker": tk, "type": "Debit Vertical", "error": str(e)})

    for spread in portfolio.get("bearish_debit_spreads", []):
        tk = spread.get("ticker", "?")
        try:
            quote = get_tradier_quote(tk, headers)
            if not quote:
                positions.append({"ticker": tk, "type": "Debit Vertical", "error": "no quote returned"})
                continue
            spot = quote.get('last') or 0
            puts = [o for o in get_tradier_chain(tk, spread["expiration"], headers) if o.get('option_type') == 'put']
            long_rows = [o for o in puts if o.get('strike') == spread['long_strike']]
            short_rows = [o for o in puts if o.get('strike') == spread['short_strike']]
            if not (long_rows and short_rows):
                positions.append({"ticker": tk, "type": "Debit Vertical", "error": f"couldn't find one or more strikes in the {spread['expiration']} chain"})
                continue
            p_long = ((long_rows[0].get('bid') or 0) + (long_rows[0].get('ask') or 0)) / 2
            p_short = ((short_rows[0].get('bid') or 0) + (short_rows[0].get('ask') or 0)) / 2
            current_value = p_long - p_short
            pnl = (current_value - spread["entry_debit"]) * 100 * spread["contracts"]
            days_to_exp = (datetime.strptime(spread["expiration"], "%Y-%m-%d") - datetime.now()).days
            breakeven = spread["long_strike"] - spread["entry_debit"]
            max_value = spread["long_strike"] - spread["short_strike"]
            max_profit_per_share = max_value - spread["entry_debit"]
            max_profit_total = max_profit_per_share * 100 * spread["contracts"]
            profit_captured_pct = (pnl / max_profit_total * 100) if max_profit_total > 0 else None
            positions.append({
                "ticker": tk, "type": "Debit Vertical", "option_type": "put", "direction": "bearish",
                "spot": spot, "expiration": spread["expiration"],
                "days_to_exp": days_to_exp, "entry_debit": spread["entry_debit"], "current_value": current_value,
                "pnl": pnl, "contracts": spread["contracts"], "breakeven": breakeven,
                "long_strike": spread["long_strike"], "short_strike": spread["short_strike"],
                "max_profit_total": max_profit_total, "profit_captured_pct": profit_captured_pct,
            })
        except Exception as e:
            positions.append({"ticker": tk, "type": "Debit Vertical", "error": str(e)})

    for leg in portfolio.get("long_calls", []):
        tk = leg.get("ticker", "?")
        try:
            quote = get_tradier_quote(tk, headers)
            if not quote:
                positions.append({"ticker": tk, "type": "Long Call", "error": "no quote returned"})
                continue
            spot = quote.get('last') or 0
            calls = [o for o in get_tradier_chain(tk, leg["expiration"], headers) if o.get('option_type') == 'call']
            rows = [o for o in calls if o.get('strike') == leg['strike']]
            if not rows:
                positions.append({"ticker": tk, "type": "Long Call", "error": f"couldn't find strike {leg['strike']} in the {leg['expiration']} chain"})
                continue
            current_value = ((rows[0].get('bid') or 0) + (rows[0].get('ask') or 0)) / 2
            pnl = (current_value - leg["entry_cost"]) * 100 * leg["contracts"]
            days_to_exp = (datetime.strptime(leg["expiration"], "%Y-%m-%d") - datetime.now()).days
            breakeven = leg["strike"] + leg["entry_cost"]
            positions.append({
                "ticker": tk, "type": "Long Call", "option_type": "call", "direction": "bullish",
                "spot": spot, "expiration": leg["expiration"], "days_to_exp": days_to_exp,
                "entry_debit": leg["entry_cost"], "current_value": current_value, "pnl": pnl,
                "contracts": leg["contracts"], "breakeven": breakeven, "strike": leg["strike"],
                # No capped max_profit_total for a long call (unlimited upside) -- profit_captured_pct
                # deliberately left out here rather than showing a fake percentage against a fake cap.
                "max_profit_total": None, "profit_captured_pct": None,
            })
        except Exception as e:
            positions.append({"ticker": tk, "type": "Long Call", "error": str(e)})

    for leg in portfolio.get("long_puts", []):
        tk = leg.get("ticker", "?")
        try:
            quote = get_tradier_quote(tk, headers)
            if not quote:
                positions.append({"ticker": tk, "type": "Long Put", "error": "no quote returned"})
                continue
            spot = quote.get('last') or 0
            puts = [o for o in get_tradier_chain(tk, leg["expiration"], headers) if o.get('option_type') == 'put']
            rows = [o for o in puts if o.get('strike') == leg['strike']]
            if not rows:
                positions.append({"ticker": tk, "type": "Long Put", "error": f"couldn't find strike {leg['strike']} in the {leg['expiration']} chain"})
                continue
            current_value = ((rows[0].get('bid') or 0) + (rows[0].get('ask') or 0)) / 2
            pnl = (current_value - leg["entry_cost"]) * 100 * leg["contracts"]
            days_to_exp = (datetime.strptime(leg["expiration"], "%Y-%m-%d") - datetime.now()).days
            breakeven = leg["strike"] - leg["entry_cost"]
            # True hard cap for a long put is if the stock goes to literally $0 -- used only
            # to give a rough profit_captured_pct context, not treated as a realistic target.
            true_max_profit_total = (leg["strike"] - leg["entry_cost"]) * 100 * leg["contracts"]
            profit_captured_pct = (pnl / true_max_profit_total * 100) if true_max_profit_total > 0 else None
            positions.append({
                "ticker": tk, "type": "Long Put", "option_type": "put", "direction": "bearish",
                "spot": spot, "expiration": leg["expiration"], "days_to_exp": days_to_exp,
                "entry_debit": leg["entry_cost"], "current_value": current_value, "pnl": pnl,
                "contracts": leg["contracts"], "breakeven": breakeven, "strike": leg["strike"],
                "max_profit_total": true_max_profit_total, "profit_captured_pct": profit_captured_pct,
            })
        except Exception as e:
            positions.append({"ticker": tk, "type": "Long Put", "error": str(e)})

    for cal in portfolio.get("calendar_spreads", []):
        tk = cal.get("ticker", "?")
        try:
            quote = get_tradier_quote(tk, headers)
            if not quote:
                positions.append({"ticker": tk, "type": "Calendar Spread", "error": "no quote returned"})
                continue
            spot = quote.get('last') or 0
            opt_type = cal.get("option_type", "call")
            near_chain = [o for o in get_tradier_chain(tk, cal["near_expiration"], headers) if o.get('option_type') == opt_type]
            far_chain = [o for o in get_tradier_chain(tk, cal["far_expiration"], headers) if o.get('option_type') == opt_type]
            near_rows = [o for o in near_chain if o.get('strike') == cal['strike']]
            far_rows = [o for o in far_chain if o.get('strike') == cal['strike']]
            if not (near_rows and far_rows):
                positions.append({"ticker": tk, "type": "Calendar Spread", "error": f"couldn't find strike {cal['strike']} in one or both expirations ({cal['near_expiration']} / {cal['far_expiration']})"})
                continue
            p_near = ((near_rows[0].get('bid') or 0) + (near_rows[0].get('ask') or 0)) / 2
            p_far = ((far_rows[0].get('bid') or 0) + (far_rows[0].get('ask') or 0)) / 2
            current_value = p_far - p_near
            pnl = (current_value - cal["entry_debit"]) * 100 * cal["contracts"]
            days_to_exp = (datetime.strptime(cal["near_expiration"], "%Y-%m-%d") - datetime.now()).days
            positions.append({
                "ticker": tk, "type": "Calendar Spread", "option_type": opt_type, "direction": "neutral",
                "spot": spot, "expiration": cal["near_expiration"], "days_to_exp": days_to_exp,
                "entry_debit": cal["entry_debit"], "current_value": current_value, "pnl": pnl,
                "contracts": cal["contracts"], "strike": cal["strike"],
                "far_expiration": cal["far_expiration"],
                "max_profit_total": None, "profit_captured_pct": None,
            })
        except Exception as e:
            positions.append({"ticker": tk, "type": "Calendar Spread", "error": str(e)})

    return {"positions": positions}

def generate_narrative(pos):
    """Plain-language summary of a single position: where it stands, what's driving P/L,
    and general rule-of-thumb context (not personalized advice) on what many options
    traders watch for. Informational only -- not a recommendation to act."""
    if pos.get("error"):
        return f"Couldn't pull live data for {pos['ticker']}: {pos['error']}"

    lines = []
    days = pos["days_to_exp"]
    pnl = pos["pnl"]
    pct = pos.get("profit_captured_pct")

    if days < 0:
        lines.append(f"Expired {abs(days)} day(s) ago ({pos['expiration']}) -- this position should already be closed or settled.")
    else:
        lines.append(f"{days} day(s) to expiration ({pos['expiration']}).")

    if pos["type"] == "Butterfly Pin":
        dist = pos["dist_from_pin"]
        pin = pos["pin_strike"]
        wing = pos["wing_width"]
        lines.append(f"Stock is ${dist:.2f} away from the ${pin:.0f} pin target.")
        if dist <= wing * 0.3:
            lines.append("Price is sitting close to the pin -- this is the sweet spot for a butterfly, worth checking daily as expiration nears.")
        elif dist >= wing * 0.8:
            lines.append("Price has drifted well outside the profit zone -- the original pin thesis looks unlikely to play out unless it reverses.")
    elif pos["type"] == "Debit Vertical":
        breakeven = pos["breakeven"]
        short_strike = pos["short_strike"]
        bearish = pos.get("direction") == "bearish"
        lines.append(f"Breakeven is ${breakeven:.2f}; short strike (max profit point) is ${short_strike:.2f}.")
        if bearish:
            if pos["spot"] <= short_strike:
                lines.append("Stock is already at or below the short strike -- this spread is at or near max profit.")
            elif pos["spot"] > breakeven:
                lines.append("Stock is still above breakeven -- needs to move down for this to be profitable by expiration.")
        else:
            if pos["spot"] >= short_strike:
                lines.append("Stock is already at or above the short strike -- this spread is at or near max profit.")
            elif pos["spot"] < breakeven:
                lines.append("Stock is still below breakeven -- needs to move up for this to be profitable by expiration.")
    elif pos["type"] in ("Long Call", "Long Put"):
        breakeven = pos["breakeven"]
        bearish = pos["type"] == "Long Put"
        lines.append(f"Breakeven is ${breakeven:.2f}; strike is ${pos['strike']:.2f}.")
        if bearish:
            if pos["spot"] < breakeven:
                lines.append("Stock is below breakeven -- currently profitable, though further downside still adds to gains since there's no cap until $0.")
            else:
                lines.append("Stock is still above breakeven -- needs to move down for this to be profitable by expiration.")
        else:
            if pos["spot"] > breakeven:
                lines.append("Stock is above breakeven -- currently profitable, with uncapped further upside.")
            else:
                lines.append("Stock is still below breakeven -- needs to move up for this to be profitable by expiration.")

    elif pos["type"] == "Calendar Spread":
        lines.append(f"Strike: ${pos['strike']:.2f} -- short leg expires {pos['expiration']}, long leg expires {pos['far_expiration']}.")
        lines.append("No clean breakeven or max-profit figure for this one -- unlike a vertical or butterfly, a calendar's value depends on BOTH where the stock is AND how much time/volatility remains on the far leg, not just price alone.")
        if abs(pos["spot"] - pos["strike"]) / pos["strike"] < 0.02:
            lines.append("Stock is sitting close to the strike -- generally the sweet spot for a calendar, since that's where the near leg decays fastest relative to the far leg.")

    if pnl > 0 and pct is not None:
        lines.append(f"Currently up ${pnl:+.2f}, roughly {pct:.0f}% of max theoretical profit captured.")
        if pct >= 50:
            lines.append("Many options traders take profits in the 50-75% range on debit spreads rather than holding for full max, since time decay cuts both ways as expiration nears.")
    elif pnl > 0:
        lines.append(f"Currently up ${pnl:+.2f}.")
    elif pnl < 0:
        lines.append(f"Currently down ${pnl:+.2f}. Worth revisiting whether the original thesis for this trade still holds given the time remaining.")

    return " ".join(lines)

def scan_single_ticker(ticker, now=None, allow_stale_data=False):
    """Pulls option chains (yfinance), detects the ticker's regime (trend + IV
    richness), and dispatches to the strategy that regime calls for: bull call
    verticals in an uptrend, bear put verticals in a downtrend, butterflies when
    neutral."""
    setups = []
    headers = {}  # no-op, kept only because get_tradier_chain still takes it positionally
    scan_now = _as_market_time(now)
    is_open, _reason = market_status(scan_now)
    if not is_open and not allow_stale_data:
        return setups

    try:
        # Spot price. Yahoo daily bars are timestamped by trading date; reject a
        # prior-day bar during/after the session unless stale data is explicit.
        spot_hist = _yf_retry(lambda: yf.Ticker(ticker).history(period="5d"))
        if spot_hist.empty or 'Close' not in spot_hist or spot_hist['Close'].dropna().empty:
            return setups
        spot = float(spot_hist['Close'].dropna().iloc[-1])
        spot_timestamp = spot_hist['Close'].dropna().index[-1]
        spot_date = spot_timestamp.date().isoformat() if hasattr(spot_timestamp, 'date') else str(spot_timestamp)[:10]
        data_stale = spot_bar_is_stale(spot_date, scan_now)
        if data_stale and not allow_stale_data:
            return setups
        data_as_of = scan_now.isoformat(timespec='seconds')

        # 1. Get available expirations for this ticker, pick the one 30-75 days out
        expirations = get_yfinance_expirations(ticker)
        if not expirations: return setups

        target_date = get_macro_expiration(expirations)
        if not target_date: return setups

        # 2. Pull the full option chain for that expiration (bid/ask/OI/IV all included)
        options = get_tradier_chain(ticker, target_date, headers)
        if not options: return setups

        calls_list, puts_list = [], []
        for opt in options:
            greeks = opt.get('greeks') or {}
            iv = greeks.get('mid_iv') or greeks.get('smv_vol')
            if iv is None or iv <= 0.01:
                continue  # missing/placeholder IV: reject, never fabricate 35%
            row = {
                'strike': opt.get('strike'), 'expiration': target_date,
                'bid': opt.get('bid') or 0, 'ask': opt.get('ask') or 0,
                'openInterest': opt.get('open_interest') or 0, 'impliedVolatility': iv,
                'delta': greeks.get('delta')  # None if unavailable -- callers must check for this
            }
            if opt.get('option_type') == 'call':
                calls_list.append(row)
            elif opt.get('option_type') == 'put':
                puts_list.append(row)

        calls = filter_contract_liquidity(pd.DataFrame(calls_list))
        puts = filter_contract_liquidity(pd.DataFrame(puts_list))
        if calls.empty and puts.empty: return setups

        step_size = 5.0 if spot > 250 else (2.5 if spot > 100 else 1.0)
        atm_calls = pd.DataFrame()
        if not calls.empty:
            calls = calls.sort_values('strike').reset_index(drop=True)
            atm_calls = calls[(calls['strike'] >= spot * 0.90) & (calls['strike'] <= spot * 1.10)].copy()
        atm_puts = pd.DataFrame()
        if not puts.empty:
            puts = puts.sort_values('strike').reset_index(drop=True)
            atm_puts = puts[(puts['strike'] >= spot * 0.90) & (puts['strike'] <= spot * 1.10)].copy()

        if not check_volatility_environment(atm_calls): return setups

        days_to_exp = (datetime.strptime(target_date, "%Y-%m-%d") - datetime.now()).days
        avg_iv_for_regime = atm_calls['impliedVolatility'].mean() if not atm_calls.empty else 0
        regime = detect_regime(ticker, current_iv=avg_iv_for_regime)
        if regime is None: return setups
        trend = regime["trend"]
        _record_regime(trend, regime["iv_regime"])
        div_yield = get_dividend_yield(ticker)
        # Structural RSI divergence tag, appended to every setup's desc string below --
        # a conviction-raiser, not a standalone trigger. See detect_rsi_divergence()
        # docstring for the caveats (real false-signal rate; multi-week separation
        # requirement makes it hard for short-term liquidity sweeps to fake, doesn't
        # make it reliable on its own).
        divergence_tag = ""
        rd = regime.get("rsi_divergence")
        if rd:
            divergence_tag = f" | \U0001F4C8 RSI {rd['direction'].upper()} DIVERGENCE: price {rd['prior_price']}->{rd['recent_price']} vs RSI {rd['prior_rsi']}->{rd['recent_rsi']} over {rd['days_apart']}d (conviction-raiser, not standalone)"

        if trend == "bullish" and regime["iv_regime"] == "cheap" and "Long Call" in ENABLED_PAPER_STRATEGIES and not atm_calls.empty:
            # IV cheap -- the premium we'd sell to build a vertical isn't attractively
            # priced, so we give up the cost discount and just buy the call outright to
            # keep the uncapped upside instead.
            leg_row = atm_calls.iloc[(atm_calls['strike'] - spot).abs().argsort().iloc[0]].to_dict()
            strike = leg_row['strike']
            cost = leg_row['ask']
            breakeven = strike + cost
            avg_iv = leg_row['impliedVolatility']
            prob_profit = prob_finish_above(spot, breakeven, avg_iv, days_to_exp, div_yield)
            jump_adjusted = False
            next_earnings = get_next_earnings_date(ticker)
            if next_earnings is not None:
                exp_dt = pd.Timestamp(target_date)
                if pd.Timestamp.now() <= next_earnings <= exp_dt:
                    hist_returns = get_historical_earnings_returns(ticker)
                    if hist_returns:
                        p_above_jump = prob_finish_above_jump_aware(
                            spot, breakeven, regime["realized_vol"], days_to_exp, hist_returns, div_yield
                        )
                        if p_above_jump is not None:
                            prob_profit = p_above_jump
                            jump_adjusted = True
            em = expected_move(spot, regime["realized_vol"], days_to_exp)
            assumed_payoff = max(0.0, max(0.0, (spot + em) - strike) - cost)
            if 0.15 < cost <= 4.00 and assumed_payoff >= (cost * 2.0):
                model_iv = regime["realized_vol"]
                ev = expected_value([(1, "call", strike)], cost, spot, model_iv, days_to_exp, div_yield)
                target_value = cost + 0.8 * assumed_payoff
                spread_haircut = estimate_spread_haircut(cost, leg_row)
                target_value_for_exit = target_value / (1 - spread_haircut / 2)
                exit_price = exit_price_for_target(
                    "up", lambda S: bs_call_price(S, strike, avg_iv, days_to_exp, div_yield),
                    spot, target_value_for_exit
                )
                stop_target = cost * (1 - STOP_LOSS_PCT)
                stop_price = exit_price_for_target(
                    "up", lambda S: bs_call_price(S, strike, avg_iv, days_to_exp, div_yield),
                    spot, stop_target
                )
                setups.append({
                    "ticker": ticker, "type": "Long Call", "option_type": "call", "direction": "bullish",
                    "score": assumed_payoff / cost, "prob_profit": prob_profit, "ev": ev, "model_iv": model_iv,
                    "expiration": target_date, "spot_at_scan": spot, "strike": strike,
                    "net_cost": cost, "max_profit": assumed_payoff, "jump_adjusted": jump_adjusted,
                    "iv_rv_ratio": regime.get("iv_rv_ratio"), "earnings_in_window": regime.get("earnings_in_window"),
                    "desc": f"[BULLISH/CHEAP IV] BUY ${strike} C (Cost: ${cost:.2f}) | Breakeven: ${breakeven:.2f} | Max Loss: ${cost:.2f} (100% of premium) | Target Profit @ ~1SD move: ${assumed_payoff:.2f} (NOTE: calls have theoretically unlimited upside -- this is a realistic target, not a hard cap) | Exit near ${exit_price:.2f}{exit_price_caveat(exit_price, spot)} to capture ~80% of target | Stop-Loss near ${stop_price:.2f} if stock drops that far (cuts the loss at {STOP_LOSS_PCT*100:.0f}% of premium rather than riding to zero){stop_loss_caveat()} | Exp: {target_date} | Risk-neutral prob. of profit: {prob_profit*100:.0f}%{' [jump-adjusted -- uses historical earnings-day moves, not IV]' if jump_adjusted else ''} | EV: ${ev:+.2f}{(' | ⚠ EARNINGS IN RV WINDOW' if regime.get('earnings_in_window') else '')}{divergence_tag}"
                })

        elif trend == "bullish" and regime["iv_regime"] == "rich" and "Credit Put Spread" in ENABLED_PAPER_STRATEGIES and not atm_puts.empty:
            short_leg = select_strike_by_delta(atm_puts)
            if short_leg is not None:
                long_leg = next_strike_further_otm(atm_puts, short_leg['strike'], 'put')
                if long_leg is not None:
                    width = short_leg['strike'] - long_leg['strike']
                    net_credit = short_leg['bid'] - long_leg['ask']
                    max_loss = width - net_credit
                    if net_credit > 0.15 and width > 0 and net_credit >= width / 3.0 and max_loss > 0:
                        breakeven = short_leg['strike'] - net_credit
                        prob_profit = prob_finish_above(spot, breakeven, short_leg['impliedVolatility'], days_to_exp, div_yield)
                        model_iv = (short_leg['impliedVolatility'] + long_leg['impliedVolatility']) / 2
                        ev = expected_value([(-1, "put", short_leg['strike']), (1, "put", long_leg['strike'])], -net_credit, spot, model_iv, days_to_exp, div_yield)

                        def _bull_put_close_cost(S, _short=short_leg['strike'], _long=long_leg['strike'], _iv=short_leg['impliedVolatility'], _dte=days_to_exp, _dy=div_yield):
                            return bs_put_price(S, _short, _iv, _dte, _dy) - bs_put_price(S, _long, _iv, _dte, _dy)

                        spread_haircut = estimate_spread_haircut(net_credit, short_leg, long_leg)
                        take_profit_target = net_credit * (1 - CREDIT_SPREAD_TAKE_PROFIT_PCT)
                        take_profit_target_adj = take_profit_target * (1 + spread_haircut / 2)
                        take_profit_price = exit_price_for_target("down", _bull_put_close_cost, spot, take_profit_target_adj)
                        stop_target = net_credit * (1 + CREDIT_SPREAD_STOP_LOSS_MULTIPLE)
                        stop_price = exit_price_for_target("down", _bull_put_close_cost, spot, stop_target)

                        setups.append({
                            "ticker": ticker, "type": "Credit Put Spread", "option_type": "put", "direction": "bullish",
                            "score": net_credit / max_loss if max_loss > 0 else 0, "prob_profit": prob_profit, "ev": ev, "model_iv": model_iv,
                            "expiration": target_date, "spot_at_scan": spot,
                            "long_strike": long_leg['strike'], "short_strike": short_leg['strike'],
                            "net_cost": net_credit, "max_profit": net_credit,
                            "desc": f"[BULLISH/RICH IV] SELL ${short_leg['strike']} P / BUY ${long_leg['strike']} P (Credit: ${net_credit:.2f}) | Breakeven: ${breakeven:.2f} | Max Profit: ${net_credit:.2f} (capped, kept if stock stays >= ${short_leg['strike']:.2f} at exp) | Max Loss: ${max_loss:.2f} (capped) | Take-Profit: buy back near ${take_profit_price:.2f}{exit_price_caveat(take_profit_price, spot)} to lock in ~{CREDIT_SPREAD_TAKE_PROFIT_PCT*100:.0f}% of max credit | Stop-Loss: buy back near ${stop_price:.2f} if stock drops that far (cuts loss at {CREDIT_SPREAD_STOP_LOSS_MULTIPLE:.0f}x credit received){stop_loss_caveat()} | Short Delta: {abs(short_leg.get('delta') or 0):.2f} | Exp: {target_date} | Risk-neutral prob. of profit: {prob_profit*100:.0f}% | EV: ${ev:+.2f}{divergence_tag}"
                        })

        elif trend == "bullish" and len(atm_calls) >= 2:
            for idx in range(len(atm_calls) - 1):
                long_leg = atm_calls.iloc[idx].to_dict()
                short_leg = atm_calls.iloc[idx + 1].to_dict()
                strike_width = short_leg['strike'] - long_leg['strike']
                if abs(strike_width - step_size) > 0.1: continue
                net_debit = long_leg['ask'] - short_leg['bid']
                max_profit = strike_width - net_debit
                if 0.15 < net_debit <= 4.00 and max_profit >= (net_debit * 2.0):
                    # Skew-aware: value each leg at its own IV and interpolate IV to
                    # breakeven for probability. Flat average IV manufactures edge
                    # under normal skew (see leg_iv_model_value).
                    metrics = debit_vertical_metrics(
                        "call", long_leg, short_leg, net_debit, spot, days_to_exp, div_yield
                    )
                    breakeven = metrics["breakeven"]
                    prob_profit = metrics["prob_profit"]
                    model_iv = metrics["model_iv"]
                    ev = metrics["ev"]
                    target_value = net_debit + 0.8 * max_profit
                    spread_haircut = estimate_spread_haircut(net_debit, long_leg, short_leg)
                    target_value_for_exit = clamped_target_for_exit(target_value, spread_haircut, net_debit + max_profit)
                    exit_price = exit_price_for_target(
                        "up",
                        lambda S: bs_call_price(S, long_leg['strike'], long_leg['impliedVolatility'], days_to_exp, div_yield)
                                  - bs_call_price(S, short_leg['strike'], short_leg['impliedVolatility'], days_to_exp, div_yield),
                        spot, target_value_for_exit
                    )
                    stop_target = net_debit * (1 - STOP_LOSS_PCT)
                    stop_price = exit_price_for_target(
                        "up",
                        lambda S: bs_call_price(S, long_leg['strike'], long_leg['impliedVolatility'], days_to_exp, div_yield)
                                  - bs_call_price(S, short_leg['strike'], short_leg['impliedVolatility'], days_to_exp, div_yield),
                        spot, stop_target
                    )
                    setups.append({
                        "ticker": ticker, "type": "Debit Vertical", "option_type": "call", "direction": "bullish",
                        "score": max_profit / net_debit, "prob_profit": prob_profit, "ev": ev, "model_iv": model_iv,
                        "expiration": target_date, "spot_at_scan": spot,
                        "long_strike": long_leg['strike'], "short_strike": short_leg['strike'],
                        "net_cost": net_debit, "max_profit": max_profit,
                        "desc": f"[BULLISH] BUY ${long_leg['strike']} C / SELL ${short_leg['strike']} C (Cost: ${net_debit:.2f}) | Breakeven: ${breakeven:.2f} | Max Loss: ${net_debit:.2f} (capped) | Max Gain: ${max_profit:.2f} (capped, hit if stock >= ${short_leg['strike']:.2f} at exp) | Exit near ${exit_price:.2f}{exit_price_caveat(exit_price, spot)} to capture ~80% of max gain | Stop-Loss near ${stop_price:.2f} if stock drops that far (cuts the loss at {STOP_LOSS_PCT*100:.0f}% of premium rather than riding to zero){stop_loss_caveat()} | Exp: {target_date} | Risk-neutral prob. of profit: {prob_profit*100:.0f}% | EV: ${ev:+.2f}{divergence_tag}"
                    })

        elif trend == "bearish" and regime["iv_regime"] == "cheap" and "Long Put" in ENABLED_PAPER_STRATEGIES and not atm_puts.empty:
            leg_row = atm_puts.iloc[(atm_puts['strike'] - spot).abs().argsort().iloc[0]].to_dict()
            strike = leg_row['strike']
            cost = leg_row['ask']
            breakeven = strike - cost
            avg_iv = leg_row['impliedVolatility']
            prob_profit = 1 - prob_finish_above(spot, breakeven, avg_iv, days_to_exp, div_yield)
            jump_adjusted = False
            next_earnings = get_next_earnings_date(ticker)
            if next_earnings is not None:
                exp_dt = pd.Timestamp(target_date)
                if pd.Timestamp.now() <= next_earnings <= exp_dt:
                    hist_returns = get_historical_earnings_returns(ticker)
                    if hist_returns:
                        p_above_jump = prob_finish_above_jump_aware(
                            spot, breakeven, regime["realized_vol"], days_to_exp, hist_returns, div_yield
                        )
                        if p_above_jump is not None:
                            prob_profit = 1 - p_above_jump
                            jump_adjusted = True
            em = expected_move(spot, regime["realized_vol"], days_to_exp)
            assumed_payoff = max(0.0, max(0.0, strike - (spot - em)) - cost)
            if 0.15 < cost <= 4.00 and assumed_payoff >= (cost * 2.0):
                model_iv = regime["realized_vol"]
                ev = expected_value([(1, "put", strike)], cost, spot, model_iv, days_to_exp, div_yield)
                true_max_profit = strike - cost  # if the stock went to literally $0 -- not realistic, but the actual hard cap
                target_value = cost + 0.8 * assumed_payoff
                spread_haircut = estimate_spread_haircut(cost, leg_row)
                target_value_for_exit = clamped_target_for_exit(target_value, spread_haircut, strike)
                exit_price = exit_price_for_target(
                    "down", lambda S: bs_put_price(S, strike, avg_iv, days_to_exp, div_yield),
                    spot, target_value_for_exit
                )
                stop_target = cost * (1 - STOP_LOSS_PCT)
                stop_price = exit_price_for_target(
                    "down", lambda S: bs_put_price(S, strike, avg_iv, days_to_exp, div_yield),
                    spot, stop_target
                )
                setups.append({
                    "ticker": ticker, "type": "Long Put", "option_type": "put", "direction": "bearish",
                    "score": assumed_payoff / cost, "prob_profit": prob_profit, "ev": ev, "model_iv": model_iv,
                    "expiration": target_date, "spot_at_scan": spot, "strike": strike,
                    "net_cost": cost, "max_profit": assumed_payoff, "jump_adjusted": jump_adjusted,
                    "iv_rv_ratio": regime.get("iv_rv_ratio"), "earnings_in_window": regime.get("earnings_in_window"),
                    "desc": f"[BEARISH/CHEAP IV] BUY ${strike} P (Cost: ${cost:.2f}) | Breakeven: ${breakeven:.2f} | Max Loss: ${cost:.2f} (100% of premium) | Max Theoretical Profit: ${true_max_profit:.2f} (only if stock->$0 -- unrealistic) | Realistic Target Profit @ ~1SD move: ${assumed_payoff:.2f} | Exit near ${exit_price:.2f}{exit_price_caveat(exit_price, spot)} to capture ~80% of target | Stop-Loss near ${stop_price:.2f} if stock rises that far (cuts the loss at {STOP_LOSS_PCT*100:.0f}% of premium rather than riding to zero){stop_loss_caveat()} | Exp: {target_date} | Risk-neutral prob. of profit: {prob_profit*100:.0f}%{' [jump-adjusted -- uses historical earnings-day moves, not IV]' if jump_adjusted else ''} | EV: ${ev:+.2f}{(' | ⚠ EARNINGS IN RV WINDOW' if regime.get('earnings_in_window') else '')}{divergence_tag}"
                })

        elif trend == "bearish" and regime["iv_regime"] == "rich" and "Credit Call Spread" in ENABLED_PAPER_STRATEGIES and not atm_calls.empty:
            short_leg = select_strike_by_delta(atm_calls)
            if short_leg is not None:
                long_leg = next_strike_further_otm(atm_calls, short_leg['strike'], 'call')
                if long_leg is not None:
                    width = long_leg['strike'] - short_leg['strike']
                    net_credit = short_leg['bid'] - long_leg['ask']
                    max_loss = width - net_credit
                    if net_credit > 0.15 and width > 0 and net_credit >= width / 3.0 and max_loss > 0:
                        breakeven = short_leg['strike'] + net_credit
                        prob_profit = 1 - prob_finish_above(spot, breakeven, short_leg['impliedVolatility'], days_to_exp, div_yield)
                        model_iv = (short_leg['impliedVolatility'] + long_leg['impliedVolatility']) / 2
                        ev = expected_value([(-1, "call", short_leg['strike']), (1, "call", long_leg['strike'])], -net_credit, spot, model_iv, days_to_exp, div_yield)

                        def _bear_call_close_cost(S, _short=short_leg['strike'], _long=long_leg['strike'], _iv=short_leg['impliedVolatility'], _dte=days_to_exp, _dy=div_yield):
                            return bs_call_price(S, _short, _iv, _dte, _dy) - bs_call_price(S, _long, _iv, _dte, _dy)

                        spread_haircut = estimate_spread_haircut(net_credit, short_leg, long_leg)
                        take_profit_target = net_credit * (1 - CREDIT_SPREAD_TAKE_PROFIT_PCT)
                        take_profit_target_adj = take_profit_target * (1 + spread_haircut / 2)
                        take_profit_price = exit_price_for_target("up", _bear_call_close_cost, spot, take_profit_target_adj)
                        stop_target = net_credit * (1 + CREDIT_SPREAD_STOP_LOSS_MULTIPLE)
                        stop_price = exit_price_for_target("up", _bear_call_close_cost, spot, stop_target)

                        setups.append({
                            "ticker": ticker, "type": "Credit Call Spread", "option_type": "call", "direction": "bearish",
                            "score": net_credit / max_loss if max_loss > 0 else 0, "prob_profit": prob_profit, "ev": ev, "model_iv": model_iv,
                            "expiration": target_date, "spot_at_scan": spot,
                            "long_strike": long_leg['strike'], "short_strike": short_leg['strike'],
                            "net_cost": net_credit, "max_profit": net_credit,
                            "desc": f"[BEARISH/RICH IV] SELL ${short_leg['strike']} C / BUY ${long_leg['strike']} C (Credit: ${net_credit:.2f}) | Breakeven: ${breakeven:.2f} | Max Profit: ${net_credit:.2f} (capped, kept if stock stays <= ${short_leg['strike']:.2f} at exp) | Max Loss: ${max_loss:.2f} (capped) | Take-Profit: buy back near ${take_profit_price:.2f}{exit_price_caveat(take_profit_price, spot)} to lock in ~{CREDIT_SPREAD_TAKE_PROFIT_PCT*100:.0f}% of max credit | Stop-Loss: buy back near ${stop_price:.2f} if stock rises that far (cuts loss at {CREDIT_SPREAD_STOP_LOSS_MULTIPLE:.0f}x credit received){stop_loss_caveat()} | Short Delta: {abs(short_leg.get('delta') or 0):.2f} | Exp: {target_date} | Risk-neutral prob. of profit: {prob_profit*100:.0f}% | EV: ${ev:+.2f}{divergence_tag}"
                        })

        elif trend == "bearish" and len(atm_puts) >= 2:
            for idx in range(len(atm_puts) - 1):
                # Bear put vertical: BUY the higher strike, SELL the lower strike --
                # mirror image of the bull call vertical above.
                short_leg = atm_puts.iloc[idx].to_dict()      # lower strike, sold
                long_leg = atm_puts.iloc[idx + 1].to_dict()   # higher strike, bought
                strike_width = long_leg['strike'] - short_leg['strike']
                if abs(strike_width - step_size) > 0.1: continue
                net_debit = long_leg['ask'] - short_leg['bid']
                max_profit = strike_width - net_debit
                if 0.15 < net_debit <= 4.00 and max_profit >= (net_debit * 2.0):
                    # Skew-aware -- same reasoning as the bull vertical: leg-IV
                    # valuation, IV interpolated to breakeven for probability.
                    metrics = debit_vertical_metrics(
                        "put", long_leg, short_leg, net_debit, spot, days_to_exp, div_yield
                    )
                    breakeven = metrics["breakeven"]
                    prob_profit = metrics["prob_profit"]
                    model_iv = metrics["model_iv"]
                    ev = metrics["ev"]
                    target_value = net_debit + 0.8 * max_profit
                    spread_haircut = estimate_spread_haircut(net_debit, long_leg, short_leg)
                    target_value_for_exit = clamped_target_for_exit(target_value, spread_haircut, net_debit + max_profit)
                    exit_price = exit_price_for_target(
                        "down",
                        lambda S: bs_put_price(S, long_leg['strike'], long_leg['impliedVolatility'], days_to_exp, div_yield)
                                  - bs_put_price(S, short_leg['strike'], short_leg['impliedVolatility'], days_to_exp, div_yield),
                        spot, target_value_for_exit
                    )
                    stop_target = net_debit * (1 - STOP_LOSS_PCT)
                    stop_price = exit_price_for_target(
                        "down",
                        lambda S: bs_put_price(S, long_leg['strike'], long_leg['impliedVolatility'], days_to_exp, div_yield)
                                  - bs_put_price(S, short_leg['strike'], short_leg['impliedVolatility'], days_to_exp, div_yield),
                        spot, stop_target
                    )
                    setups.append({
                        "ticker": ticker, "type": "Debit Vertical", "option_type": "put", "direction": "bearish",
                        "score": max_profit / net_debit, "prob_profit": prob_profit, "ev": ev, "model_iv": model_iv,
                        "expiration": target_date, "spot_at_scan": spot,
                        "long_strike": long_leg['strike'], "short_strike": short_leg['strike'],
                        "net_cost": net_debit, "max_profit": max_profit,
                        "desc": f"[BEARISH] BUY ${long_leg['strike']} P / SELL ${short_leg['strike']} P (Cost: ${net_debit:.2f}) | Breakeven: ${breakeven:.2f} | Max Loss: ${net_debit:.2f} (capped) | Max Gain: ${max_profit:.2f} (capped, hit if stock <= ${short_leg['strike']:.2f} at exp) | Exit near ${exit_price:.2f}{exit_price_caveat(exit_price, spot)} to capture ~80% of max gain | Stop-Loss near ${stop_price:.2f} if stock rises that far (cuts the loss at {STOP_LOSS_PCT*100:.0f}% of premium rather than riding to zero){stop_loss_caveat()} | Exp: {target_date} | Risk-neutral prob. of profit: {prob_profit*100:.0f}% | EV: ${ev:+.2f}{divergence_tag}"
                    })

        elif trend == "neutral" and regime["iv_regime"] == "cheap" and ({"Long Straddle", "Long Strangle"} & ENABLED_PAPER_STRATEGIES) and not atm_calls.empty and not atm_puts.empty:
            # IV cheap relative to actual recent movement -- premium looks underpriced for
            # the moves this stock has actually been making, so buying it (straddle/strangle)
            # is more attractive here than selling it via a butterfly.
            # Use REALIZED volatility (not the option's own cheap IV) to estimate the
            # expected move. The whole thesis here is "IV is underpricing how much this
            # stock actually moves" -- so the payoff estimate should reflect that real
            # movement, not the same cheap IV that's mispricing the options in the first
            # place (which would be circular and understate the opportunity).
            em = expected_move(spot, regime["realized_vol"], days_to_exp)

            # Long straddle: same strike, nearest to spot, present in both calls and puts
            common_strikes = sorted(set(atm_calls['strike']) & set(atm_puts['strike']))
            if common_strikes:
                straddle_strike = min(common_strikes, key=lambda k: abs(k - spot))
                call_leg = atm_calls[atm_calls['strike'] == straddle_strike].iloc[0].to_dict()
                put_leg = atm_puts[atm_puts['strike'] == straddle_strike].iloc[0].to_dict()
                net_cost = call_leg['ask'] + put_leg['ask']
                breakeven_up = straddle_strike + net_cost
                breakeven_down = straddle_strike - net_cost
                avg_iv = (call_leg['impliedVolatility'] + put_leg['impliedVolatility']) / 2
                # Skew-aware: even at the SAME strike, calls and puts often carry slightly
                # different IV (skew/put-call parity noise in the quotes). Price the upside
                # breakeven with the call's own IV and the downside breakeven with the put's.
                prob_profit = prob_finish_above(spot, breakeven_up, call_leg['impliedVolatility'], days_to_exp, div_yield) + (1 - prob_finish_above(spot, breakeven_down, put_leg['impliedVolatility'], days_to_exp, div_yield))
                prob_profit = min(1.0, prob_profit)
                assumed_payoff = max(0.0,
                    straddle_payoff_at_price(spot + em, straddle_strike) - net_cost,
                    straddle_payoff_at_price(spot - em, straddle_strike) - net_cost)
                if 0.15 < net_cost <= 4.00 and assumed_payoff >= (net_cost * 2.0):
                    model_iv = regime["realized_vol"]
                    ev = expected_value([(1, "call", straddle_strike), (1, "put", straddle_strike)], net_cost, spot, model_iv, days_to_exp, div_yield)
                    setups.append({
                        "ticker": ticker, "type": "Long Straddle", "option_type": "both", "direction": "neutral",
                        "score": assumed_payoff / net_cost, "prob_profit": prob_profit, "ev": ev, "model_iv": model_iv,
                        "expiration": target_date, "spot_at_scan": spot, "strike": straddle_strike,
                        "net_cost": net_cost, "max_profit": assumed_payoff,
                        "iv_rv_ratio": regime.get("iv_rv_ratio"), "earnings_in_window": regime.get("earnings_in_window"),
                        "desc": f"[NEUTRAL/CHEAP IV] BUY ${straddle_strike} C + BUY ${straddle_strike} P (Cost: ${net_cost:.2f}) | Breakevens: ${breakeven_down:.2f} / ${breakeven_up:.2f} | Max Loss: ${net_cost:.2f} (capped, if stock pins exactly at ${straddle_strike}) | Target Profit @ ~1SD move: ${assumed_payoff:.2f} (uncapped upside, no clean 80%-exit price since both legs move together) | Exp: {target_date} | Risk-neutral prob. of profit: {prob_profit*100:.0f}% | EV: ${ev:+.2f}{(' | ⚠ EARNINGS IN RV WINDOW' if regime.get('earnings_in_window') else '')}{divergence_tag}"
                    })

            # Long strangle: nearest OTM call above spot, nearest OTM put below spot
            otm_calls = atm_calls[atm_calls['strike'] > spot]
            otm_puts = atm_puts[atm_puts['strike'] < spot]
            if not otm_calls.empty and not otm_puts.empty:
                call_leg = otm_calls.loc[otm_calls['strike'].idxmin()].to_dict()
                put_leg = otm_puts.loc[otm_puts['strike'].idxmax()].to_dict()
                net_cost = call_leg['ask'] + put_leg['ask']
                breakeven_up = call_leg['strike'] + net_cost
                breakeven_down = put_leg['strike'] - net_cost
                avg_iv = (call_leg['impliedVolatility'] + put_leg['impliedVolatility']) / 2
                # Skew-aware: call and put strikes are DIFFERENT here, so this is the
                # clearest case for it -- OTM puts routinely trade richer than OTM calls
                # (crash-risk premium). Blending would understate downside tail probability
                # and overstate upside tail probability. Each breakeven uses its own leg's IV.
                prob_profit = prob_finish_above(spot, breakeven_up, call_leg['impliedVolatility'], days_to_exp, div_yield) + (1 - prob_finish_above(spot, breakeven_down, put_leg['impliedVolatility'], days_to_exp, div_yield))
                prob_profit = min(1.0, prob_profit)
                assumed_payoff = max(0.0,
                    strangle_payoff_at_price(spot + em, call_leg['strike'], put_leg['strike']) - net_cost,
                    strangle_payoff_at_price(spot - em, call_leg['strike'], put_leg['strike']) - net_cost)
                if 0.15 < net_cost <= 4.00 and assumed_payoff >= (net_cost * 2.0):
                    model_iv = regime["realized_vol"]
                    ev = expected_value([(1, "call", call_leg['strike']), (1, "put", put_leg['strike'])], net_cost, spot, model_iv, days_to_exp, div_yield)
                    setups.append({
                        "ticker": ticker, "type": "Long Strangle", "option_type": "both", "direction": "neutral",
                        "score": assumed_payoff / net_cost, "prob_profit": prob_profit, "ev": ev, "model_iv": model_iv,
                        "expiration": target_date, "spot_at_scan": spot,
                        "call_strike": call_leg['strike'], "put_strike": put_leg['strike'],
                        "net_cost": net_cost, "max_profit": assumed_payoff,
                        "iv_rv_ratio": regime.get("iv_rv_ratio"), "earnings_in_window": regime.get("earnings_in_window"),
                        "desc": f"[NEUTRAL/CHEAP IV] BUY ${call_leg['strike']} C + BUY ${put_leg['strike']} P (Cost: ${net_cost:.2f}) | Breakevens: ${breakeven_down:.2f} / ${breakeven_up:.2f} | Max Loss: ${net_cost:.2f} (capped, if stock finishes between the two strikes) | Target Profit @ ~1SD move: ${assumed_payoff:.2f} (uncapped upside, no clean 80%-exit price since both legs move together) | Exp: {target_date} | Risk-neutral prob. of profit: {prob_profit*100:.0f}% | EV: ${ev:+.2f}{(' | ⚠ EARNINGS IN RV WINDOW' if regime.get('earnings_in_window') else '')}{divergence_tag}"
                    })

        elif trend == "neutral" and regime["iv_regime"] == "rich" and "Iron Condor" in ENABLED_PAPER_STRATEGIES and not atm_calls.empty and not atm_puts.empty:
            put_short = select_strike_by_delta(atm_puts)
            call_short = select_strike_by_delta(atm_calls)
            if put_short is not None and call_short is not None:
                put_long = next_strike_further_otm(atm_puts, put_short['strike'], 'put')
                call_long = next_strike_further_otm(atm_calls, call_short['strike'], 'call')
                if put_long is not None and call_long is not None:
                    put_width = put_short['strike'] - put_long['strike']
                    call_width = call_long['strike'] - call_short['strike']
                    net_credit = (put_short['bid'] - put_long['ask']) + (call_short['bid'] - call_long['ask'])
                    max_loss = max(put_width, call_width) - net_credit
                    if net_credit > 0.15 and put_width > 0 and call_width > 0 and max_loss > 0:
                        breakeven_low = put_short['strike'] - net_credit
                        breakeven_high = call_short['strike'] + net_credit
                        prob_profit = (prob_finish_above(spot, breakeven_low, put_short['impliedVolatility'], days_to_exp, div_yield)
                                       - prob_finish_above(spot, breakeven_high, call_short['impliedVolatility'], days_to_exp, div_yield))
                        model_iv = (put_short['impliedVolatility'] + put_long['impliedVolatility'] + call_short['impliedVolatility'] + call_long['impliedVolatility']) / 4
                        ev = expected_value([(-1, "put", put_short['strike']), (1, "put", put_long['strike']), (-1, "call", call_short['strike']), (1, "call", call_long['strike'])], -net_credit, spot, model_iv, days_to_exp, div_yield)

                        setups.append({
                            "ticker": ticker, "type": "Iron Condor", "option_type": "both", "direction": "neutral",
                            "score": net_credit / max_loss if max_loss > 0 else 0, "prob_profit": prob_profit, "ev": ev, "model_iv": model_iv,
                            "expiration": target_date, "spot_at_scan": spot,
                            "put_strike": put_short['strike'], "put_long_strike": put_long['strike'],
                            "call_strike": call_short['strike'], "call_long_strike": call_long['strike'],
                            "net_cost": net_credit, "max_profit": net_credit,
                            "desc": f"[NEUTRAL/RICH IV] SELL ${put_short['strike']} P / BUY ${put_long['strike']} P + SELL ${call_short['strike']} C / BUY ${call_long['strike']} C (Credit: ${net_credit:.2f}) | Breakevens: ${breakeven_low:.2f} / ${breakeven_high:.2f} | Max Profit: ${net_credit:.2f} (capped, kept if stock stays between the short strikes at exp) | Max Loss: ${max_loss:.2f} (capped, worse-case wing) | Take-Profit target: buy back once cost to close drops to ~{CREDIT_SPREAD_TAKE_PROFIT_PCT*100:.0f}% of credit received -- no single clean exit PRICE since both wings move independently, watch position value directly instead | Stop-Loss: cut if cost to close reaches ~{CREDIT_SPREAD_STOP_LOSS_MULTIPLE:.0f}x credit received | Put Delta: {abs(put_short.get('delta') or 0):.2f} / Call Delta: {abs(call_short.get('delta') or 0):.2f} | Exp: {target_date} | Risk-neutral prob. of profit: {prob_profit*100:.0f}% | EV: ${ev:+.2f}{divergence_tag}"
                        })

        elif trend == "neutral" and ({"Butterfly Pin", "Calendar Spread"} & ENABLED_PAPER_STRATEGIES) and len(atm_calls) >= 3:
            for idx in (range(len(atm_calls) - 2) if "Butterfly Pin" in ENABLED_PAPER_STRATEGIES else []):
                low_leg = atm_calls.iloc[idx].to_dict()
                mid_leg = atm_calls.iloc[idx + 1].to_dict()
                high_leg = atm_calls.iloc[idx + 2].to_dict()
                if (mid_leg['strike'] - low_leg['strike']) == (high_leg['strike'] - mid_leg['strike']) and abs((mid_leg['strike'] - low_leg['strike']) - step_size) < 0.1:
                    wing_width = mid_leg['strike'] - low_leg['strike']
                    net_cost = low_leg['ask'] + high_leg['ask'] - (2 * mid_leg['bid'])
                    max_bfly_profit = wing_width - net_cost
                    if 0.15 < net_cost <= 4.00 and max_bfly_profit >= (net_cost * 2.0):
                        breakeven_low = low_leg['strike'] + net_cost
                        breakeven_high = high_leg['strike'] - net_cost
                        avg_iv = (low_leg['impliedVolatility'] + mid_leg['impliedVolatility'] + high_leg['impliedVolatility']) / 3
                        # Skew-aware: breakeven_low sits near the low (put-side-equivalent)
                        # wing and breakeven_high near the high wing -- use each wing's own
                        # IV rather than a 3-way blend that washes out the skew between them.
                        prob_profit = prob_finish_above(spot, breakeven_low, low_leg['impliedVolatility'], days_to_exp, div_yield) - prob_finish_above(spot, breakeven_high, high_leg['impliedVolatility'], days_to_exp, div_yield)
                        prob_profit = max(0.0, prob_profit)
                        model_iv = avg_iv
                        ev = expected_value([(1, "call", low_leg['strike']), (-2, "call", mid_leg['strike']), (1, "call", high_leg['strike'])], net_cost, spot, model_iv, days_to_exp, div_yield)
                        target_value = net_cost + 0.8 * max_bfly_profit
                        spread_haircut = estimate_spread_haircut(net_cost, low_leg, mid_leg, mid_leg, high_leg)
                        target_value_for_search = clamped_target_for_exit(target_value, spread_haircut, wing_width)

                        def _bfly_value(S, _low=low_leg['strike'], _mid=mid_leg['strike'], _high=high_leg['strike'], _iv=avg_iv, _dte=days_to_exp, _dy=div_yield):
                            return (bs_call_price(S, _low, _iv, _dte, _dy) + bs_call_price(S, _high, _iv, _dte, _dy)
                                    - 2 * bs_call_price(S, _mid, _iv, _dte, _dy))

                        # Payoff peaks AT the pin (mid_strike) and falls off both directions --
                        # not monotonic across the whole price axis, so bound the search to the
                        # segment between current spot and the pin itself, where it IS monotonic.
                        _lo, _hi = sorted([spot, mid_leg['strike']])
                        for _ in range(60):
                            _test = (_lo + _hi) / 2
                            _v = _bfly_value(_test)
                            moving_toward_pin_increases_value = spot < mid_leg['strike']
                            if (_v < target_value_for_search) == moving_toward_pin_increases_value:
                                _lo = _test
                            else:
                                _hi = _test
                        exit_price = (_lo + _hi) / 2

                        setups.append({
                            "ticker": ticker, "type": "Butterfly Pin", "option_type": "call", "direction": "neutral",
                            "score": max_bfly_profit / net_cost, "prob_profit": prob_profit, "ev": ev, "model_iv": model_iv,
                            "expiration": target_date, "spot_at_scan": spot,
                            "low_strike": low_leg['strike'], "mid_strike": mid_leg['strike'], "high_strike": high_leg['strike'],
                            "net_cost": net_cost, "max_profit": max_bfly_profit,
                            "desc": f"[NEUTRAL] Pin Target ${mid_leg['strike']} (${low_leg['strike']}/{mid_leg['strike']}/{high_leg['strike']}) (Cost: ${net_cost:.2f}) | Breakevens: ${breakeven_low:.2f} / ${breakeven_high:.2f} | Max Loss: ${net_cost:.2f} (capped) | Max Gain: ${max_bfly_profit:.2f} (capped, only at exact pin ${mid_leg['strike']:.2f} at exp) | Stock needs to reach ~${exit_price:.2f}{exit_price_caveat(exit_price, spot)} to capture ~80% of max gain | Exp: {target_date} | Risk-neutral prob. in profit zone: {prob_profit*100:.0f}% | EV: ${ev:+.2f}{divergence_tag}"
                        })

            # Calendar spread candidate: only when the near-term option is pricing in
            # meaningfully MORE volatility than the far-term one (term structure
            # inversion) -- classic setup around an upcoming near-term catalyst. Added
            # alongside butterflies, not instead of them; the EV ranking decides which
            # surfaces higher.
            near_date = get_near_term_expiration(expirations, target_date) if "Calendar Spread" in ENABLED_PAPER_STRATEGIES else None
            if near_date and not atm_calls.empty:
                try:
                    near_options = get_tradier_chain(ticker, near_date, headers)
                    near_calls_list = []
                    for opt in near_options:
                        if opt.get('option_type') != 'call': continue
                        g = opt.get('greeks') or {}
                        near_iv = g.get('mid_iv') or g.get('smv_vol')
                        if near_iv is None or near_iv <= 0.01:
                            continue
                        near_calls_list.append({
                            'strike': opt.get('strike'), 'bid': opt.get('bid') or 0, 'ask': opt.get('ask') or 0,
                            'openInterest': opt.get('open_interest') or 0,
                            'impliedVolatility': near_iv
                        })
                    near_calls = filter_contract_liquidity(pd.DataFrame(near_calls_list))
                    if not near_calls.empty:
                        near_atm = near_calls[(near_calls['strike'] >= spot * 0.90) & (near_calls['strike'] <= spot * 1.10)]
                        back_atm_iv = atm_calls['impliedVolatility'].mean()
                        near_atm_iv = near_atm['impliedVolatility'].mean() if not near_atm.empty else 0
                        if near_atm_iv > 0 and back_atm_iv > 0 and (near_atm_iv / back_atm_iv) >= 1.15:
                            common = sorted(set(atm_calls['strike']) & set(near_atm['strike']))
                            if common:
                                cal_strike = min(common, key=lambda k: abs(k - spot))
                                back_leg = atm_calls[atm_calls['strike'] == cal_strike].iloc[0].to_dict()
                                near_leg = near_atm[near_atm['strike'] == cal_strike].iloc[0].to_dict()
                                net_cost = back_leg['ask'] - near_leg['bid']
                                near_days = (datetime.strptime(near_date, "%Y-%m-%d") - datetime.now()).days
                                remaining_days = days_to_exp - near_days
                                if 0.15 < net_cost <= 4.00 and remaining_days > 0:
                                    # ROUGH estimate only -- assumes the stock stays exactly
                                    # at today's spot AND back-month IV is unchanged by the
                                    # time the near leg expires. Real calendar spreads often
                                    # profit mainly from an IV CRUSH after a catalyst passes,
                                    # which this does not model at all. Treat this as a
                                    # coarse ranking signal, not a price target.
                                    assumed_back_value = bs_call_price(spot, cal_strike, back_leg['impliedVolatility'], remaining_days, div_yield)
                                    near_intrinsic_at_exp = max(0.0, spot - cal_strike)
                                    assumed_value_at_near_exp = assumed_back_value - near_intrinsic_at_exp
                                    assumed_profit = assumed_value_at_near_exp - net_cost
                                    near_em = expected_move(spot, near_leg['impliedVolatility'], near_days)
                                    prob_profit = prob_finish_above(spot, cal_strike - near_em, near_leg['impliedVolatility'], near_days, div_yield) - prob_finish_above(spot, cal_strike + near_em, near_leg['impliedVolatility'], near_days, div_yield)
                                    prob_profit = max(0.0, min(1.0, prob_profit))
                                    if assumed_profit >= (net_cost * 1.0):  # lower bar than other strategies -- this estimate is coarser
                                        model_iv = near_leg['impliedVolatility']
                                        ev = expected_calendar_ev(spot, cal_strike, near_leg['impliedVolatility'], back_leg['impliedVolatility'], near_days, remaining_days, net_cost, div_yield)
                                        setups.append({
                                            "ticker": ticker, "type": "Calendar Spread", "option_type": "call", "direction": "neutral",
                                            "score": assumed_profit / net_cost if net_cost > 0 else 0, "prob_profit": prob_profit, "ev": ev, "model_iv": model_iv,
                                            "expiration": target_date, "near_expiration": near_date, "spot_at_scan": spot, "strike": cal_strike,
                                            "net_cost": net_cost, "max_profit": assumed_profit,
                                            "desc": f"[NEUTRAL/TERM STRUCTURE] SELL ${cal_strike} C {near_date} / BUY ${cal_strike} C {target_date} (Cost: ${net_cost:.2f} | Est. Value @ near exp (flat stock, unchanged IV): ${assumed_value_at_near_exp:.2f}) | Risk-neutral prob. stock stays near strike: {prob_profit*100:.0f}% | EV: ${ev:+.2f} -- ROUGH ESTIMATE, cannot be backtested with free data{divergence_tag}"
                                        })
                except Exception:
                    pass  # calendar candidate is a bonus signal -- don't let it break the rest of the scan
    except Exception as e:
        print(f" [!] {ticker}: {e}")
    for setup in setups:
        setup.setdefault("paper_only", "yes")
        setup.setdefault("data_as_of", data_as_of if 'data_as_of' in locals() else scan_now.isoformat(timespec='seconds'))
        setup.setdefault("spot_date", spot_date if 'spot_date' in locals() else "")
        setup.setdefault("data_stale", "yes" if ('data_stale' in locals() and data_stale) else "no")
        if 'regime' in locals() and isinstance(regime, dict):
            setup.setdefault("iv_rv_ratio", regime.get("iv_rv_ratio"))
            setup.setdefault("earnings_in_window", regime.get("earnings_in_window"))
        if not setup.get("desc", "").startswith("[PAPER ONLY]"):
            setup["desc"] = "[PAPER ONLY] " + setup.get("desc", "")
    return setups




def dedupe_best_per_ticker(setups):
    """Keeps only the single best-scoring setup per ticker, so one name with many
    near-identical strikes doesn't crowd out the rest of the universe."""
    best = {}
    for s in setups:
        t = s['ticker']
        if t not in best or s['ev'] > best[t]['ev']:
            best[t] = s
    return list(best.values())

def format_setup_list(setups, header):
    if not setups:
        return ""
    section = f"{header}\n"
    for i, setup in enumerate(setups, 1):
        section += f"{i}. [{setup['ticker'].upper()}] (Ratio: {setup['score']:.1f}:1, Est. EV: ${setup['ev']:+.2f})\n   {setup['desc']}\n\n"
    return section

def run_bulk_screener(progress=print, return_setups=False, tickers=None,
                      allow_stale_data=False, now=None, log_file=PAPER_LOG_FILE):
    """Run the clean paper-only scan.

    Defaults are deliberately conservative: trimmed liquid core universe, debit
    verticals only, regular-session/stale-data guard, local paper_log.csv with
    schema validation and first-seen dedupe. No broker or order path exists.
    """
    scan_now = _as_market_time(now)
    is_open, reason = market_status(scan_now)
    if not is_open and not allow_stale_data:
        msg = (f"PAPER ONLY -- scan not run: market is {reason}. "
               "Use --allow-stale-data only for an explicitly stale-data test; "
               "nothing was logged.")
        return (msg, {}) if return_setups else msg
    if allow_stale_data:
        progress(" [!] PAPER ONLY stale-data override enabled -- results are not live-market evidence.")

    if yf is None:
        msg = "PAPER ONLY -- yfinance is not installed. Run: pip install -r requirements.txt"
        return (msg, {}) if return_setups else msg

    selected = []
    for ticker in (tickers or PAPER_UNIVERSE):
        symbol = str(ticker).strip().upper()
        if symbol and symbol not in selected:
            selected.append(symbol)

    all_setups = []
    with _regime_counts_lock:
        _regime_counts.clear()
    progress(f" [*] PAPER ONLY debit-vertical scan: {len(selected)} candidate tickers. Checking liquidity (price/volume)...")
    liquid_tickers = filter_liquid_universe(selected, progress=progress)
    progress(f" [*] {len(liquid_tickers)} tickers passed the liquidity filter (avg volume >= {MIN_AVG_VOLUME:,}, price >= ${MIN_PRICE:.0f}).")
    if not liquid_tickers:
        msg = "PAPER ONLY -- no tickers passed the liquidity filter; nothing was logged."
        return (msg, {}) if return_setups else msg

    progress(f" [*] Scanning {len(liquid_tickers)} liquid tickers (data as of {scan_now.isoformat(timespec='seconds')})...")
    with ThreadPoolExecutor(max_workers=6) as executor:
        results = executor.map(
            lambda ticker: scan_single_ticker(ticker, now=scan_now, allow_stale_data=allow_stale_data),
            liquid_tickers,
        )
    for res_list in results:
        if res_list:
            all_setups.extend(
                setup for setup in res_list
                if setup.get('type') in ENABLED_PAPER_STRATEGIES
            )

    with _regime_counts_lock:
        if _regime_counts:
            breakdown = ", ".join(f"{k}: {v}" for k, v in sorted(_regime_counts.items(), key=lambda x: -x[1]))
            progress(f" [*] Regime breakdown (trend/IV) across scanned tickers -- {breakdown}")

    written = 0
    if all_setups:
        try:
            written = log_setups(all_setups, log_file=log_file)
            progress(
                f" [*] Paper log: {written} new candidate(s) written to {log_file}; "
                f"{len(all_setups) - written} duplicate(s) skipped."
            )
        except ValueError as e:
            progress(f" [!] {e}")

    # Show the best paper candidates even when model EV is negative after crossing
    # the spread. That is calibration evidence, not a trade recommendation.
    verticals = [s for s in all_setups if s['type'] == 'Debit Vertical']
    top_verticals = sorted(dedupe_best_per_ticker(verticals), key=lambda x: x['ev'], reverse=True)[:3]
    grouped = {"Debit Verticals": top_verticals}
    if not top_verticals:
        msg = ("PAPER ONLY -- no debit-vertical candidates cleared the liquidity, IV, "
               "width, and payoff filters in this scan. Nothing to grade from this run.")
        return (msg, {}) if return_setups else msg

    summary = (
        "PAPER ONLY -- debit verticals only; no orders can be placed by this tool.\n"
        "EV integrates the actual expiration payoff under the model distribution and "
        "uses ask/bid entry pricing, so negative EV means the model sees no edge after "
        "crossing the spread. Probability is risk-neutral, not a real-world forecast.\n\n"
    )
    summary += format_setup_list(
        top_verticals,
        "=== TOP PAPER DEBIT VERTICALS (1 per ticker, ranked by model EV) ===",
    )
    return (summary, grouped) if return_setups else summary


def main(argv=None):
    parser = argparse.ArgumentParser(description="Options Intelligence Desk -- paper-only revival")
    parser.add_argument("--paper-scan", action="store_true",
                        help="run the paper-only debit-vertical scan and exit")
    parser.add_argument("--tickers", default="",
                        help="comma-separated tickers (default: trimmed paper core universe)")
    parser.add_argument("--allow-stale-data", action="store_true",
                        help="explicitly allow closed-market/stale-bar testing; results are flagged stale")
    parser.add_argument("--log-file", default=PAPER_LOG_FILE,
                        help=f"paper log path (default: {PAPER_LOG_FILE})")
    args = parser.parse_args(argv)

    tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()] or None
    if args.paper_scan:
        print(run_bulk_screener(
            tickers=tickers,
            allow_stale_data=args.allow_stale_data,
            log_file=args.log_file,
        ))
        return 0

    print("\n╔" + "═" * 44 + "╗")
    print("║          OPTIONS INTELLIGENCE DESK         ║")
    print("║              PAPER ONLY SCREENER           ║")
    print("╚" + "═" * 44 + "╝")
    print(" 1: Legacy live portfolio status (read-only tracker)")
    print(" 2: Run paper-only debit-vertical screener")
    print("─" * 46)
    choice = input(" -> Select active track (1 or 2): ").strip()
    if choice == "1":
        try:
            while True:
                os.system('cls' if os.name == 'nt' else 'clear')
                print(track_live_portfolio())
                print(" [*] Streaming live... Press Ctrl + C to exit tracker deck loop.")
                time.sleep(30)
        except KeyboardInterrupt:
            print("\n [!] Exiting live stream tracker deck.")
    elif choice == "2":
        print(run_bulk_screener(
            tickers=tickers,
            allow_stale_data=args.allow_stale_data,
            log_file=args.log_file,
        ))
    else:
        print("Invalid choice selected.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
