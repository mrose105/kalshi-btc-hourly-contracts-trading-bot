"""Compare live Kalshi book quality across instruments. Read-only.

Built to answer whether an instrument other than BTC could carry the position
sizes BTC cannot: size_slippage.py put the BTC ceiling at ~$164/position, far
short of the $1,000 the account wants to deploy.

MUST BE RUN DURING THE INSTRUMENT'S TRADING HOURS. SPX (KXINXU/KXINX) and Nasdaq
trade 09:30-16:00 ET; BTC is 24/7. Run pre-market and the index books read as
10c spreads with empty ladders, which is the clock, not the market —
instrument.py records 1-2c near-money spreads on KXINXU during hours. A reading
taken outside hours is worthless and this prints a warning when it takes one.

WHAT MATTERS, in order:
  spread      the strategy's whole gross edge is ~1.66% of notional, and a 10c
              spread on a $0.70 contract is 14%. Nothing else can rescue a wide
              spread.
  bid size    top-of-book resting size, which is what caps a position before
              slippage starts. BTC's median is ~50; $1,000 needs ~1,282.
  two-sided%  how much of the ladder is quotable at all.

Reports MEDIAN and p90 separately because index depth is bimodal: most strikes
near-empty, a few near-money ones holding thousands. A mean hides that.

Usage:
    python3 book_compare.py                 # default index + BTC set
    python3 book_compare.py KXBTC KXINXU
"""
from __future__ import annotations

import datetime as dt
import os
import statistics as st
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_bot import KalshiClient

DEFAULT = ("KXBTC", "KXINXU", "KXINX", "NASDAQ100I", "NASDAQ100U", "NASDAQ100")
GROSS_EDGE_PCT = 1.66          # % of notional, measured on BTC


def _f(m, k):
    try:
        return float(m.get(k) or 0)
    except Exception:
        return 0.0


def main() -> None:
    series = sys.argv[1:] or list(DEFAULT)
    now_et = dt.datetime.now(ZoneInfo("America/New_York"))
    is_hours = (now_et.weekday() < 5
                and dt.time(9, 30) <= now_et.time() <= dt.time(16, 0))
    print(f"\n  {now_et:%Y-%m-%d %H:%M %Z}  —  equity hours: "
          f"{'YES' if is_hours else 'NO'}")
    if not is_hours:
        print("  ⚠️  OUTSIDE 09:30-16:00 ET. Index books (KXINXU/KXINX/NASDAQ*)")
        print("      are pre/post-market: wide spreads and empty ladders here are")
        print("      the CLOCK, not the market. Re-run during hours before")
        print("      concluding anything about them. BTC trades 24/7 and is fine.")

    c = KalshiClient(os.environ["KALSHI_API_KEY_ID"],
                     os.environ["KALSHI_PRIVATE_KEY_PATH"])
    print(f"\n  {'series':<12}{'open':>6}{'2-sided':>9}{'vol24h':>9}"
          f"{'spread':>8}{'bid med':>9}{'bid p90':>9}{'bid max':>9}"
          f"{'spread % of notional':>22}")
    for s in series:
        try:
            ms = c.get("/markets", {"series_ticker": s, "status": "open",
                                    "limit": 1000}).get("markets", [])
        except Exception as e:
            print(f"  {s:<12}  error: {str(e)[:50]}")
            continue
        two = [m for m in ms
               if _f(m, "yes_bid_dollars") > 0 and _f(m, "yes_ask_dollars") > 0]
        vol = sum(_f(m, "volume_24h_fp") for m in ms)
        if not two:
            print(f"  {s:<12}{len(ms):>6}{0:>9}{vol:>9,.0f}"
                  f"{'-':>8}{'-':>9}{'-':>9}{'-':>9}{'-':>22}")
            continue
        sp = [_f(m, "yes_ask_dollars") - _f(m, "yes_bid_dollars") for m in two]
        mid = [(_f(m, "yes_ask_dollars") + _f(m, "yes_bid_dollars")) / 2
               for m in two]
        sz = sorted(_f(m, "yes_bid_size_fp") for m in two)
        med_sp = st.median(sp)
        # Half the spread is what crossing costs, as a share of the price paid.
        cost = [100 * (a / 2) / p for a, p in zip(sp, mid) if p > 0]
        print(f"  {s:<12}{len(ms):>6}{len(two):>9}{vol:>9,.0f}"
              f"{100*med_sp:>7.1f}c{st.median(sz):>9,.0f}"
              f"{sz[int(len(sz)*0.9)]:>9,.0f}{sz[-1]:>9,.0f}"
              f"{st.median(cost) if cost else 0:>21.1f}%")
    print(f"\n  Last column is HALF the spread as a share of price — what it costs")
    print(f"  to cross. Compare against a gross edge of {GROSS_EDGE_PCT:.2f}% of")
    print(f"  notional: anything at or above that cannot be traded profitably,")
    print(f"  whatever the depth.\n")


if __name__ == "__main__":
    main()
