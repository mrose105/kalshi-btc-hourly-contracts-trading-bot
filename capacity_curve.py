"""How large can a BOUNDARY_NO position get before the book stops supplying it?

Current positions are 11-13 contracts, about $10. The question is whether the
same trade works at $1,000 — roughly 1,200 contracts at a $0.85 NO cost.

This is a DEPTH question, not a model question, so it is measured against the
`books` stream: real resting orders, every ~5s, across ~212 tickers a day. The
backtest cannot answer it — build_ladder() synthesises Kalshi's prices from
DistModel, so it has no book at all.

MECHANICS, matching portfolio.py exactly. Buying NO means selling YES into
resting YES bids, so a NO position is filled by walking `yes` levels and paying
an effective price of (100 - yes_bid) per contract. The walk consumes the
HIGHEST yes bids first, because those are the CHEAPEST NO. A real IOC-limit
never fills worse than its limit, so the walk stops once the effective NO price
would exceed the signal's no_cost.

    portfolio.py:950
        self._walk_book(yes_levels, count, transform=lambda p: 100 - p,
                        limit_price_c=no_cost * 100)

WHAT IS REPORTED. For each qualifying book snapshot, the blended fill price for
a range of sizes, plus how often the book cannot supply that size at all within
the limit. Slippage is measured against the 12-contract fill — the size actually
being traded today — so the numbers read as "what scaling up costs from here".

Run:  python3 capacity_curve.py
"""
import argparse
import datetime as dt
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot import config as C
from kalshi_btc_bot.fees import taker_fee
from boundary_no_quote_replay import tolerant_jsonl_gz
from books_rebuild import top_of_book, band_from_ticker

SIZES = (12, 50, 100, 250, 500, 1200, 2400)


def walk(levels, target, limit_c):
    """(filled, blended_price_dollars) — mirrors Portfolio._walk_book for NO."""
    parsed = []
    for lv in levels or []:
        try:
            parsed.append((float(lv[0]), float(lv[1])))
        except (TypeError, ValueError, IndexError):
            continue
    filled, cost_c = 0, 0.0
    for price_c, qty in sorted(parsed, key=lambda x: -x[0]):
        if filled >= target:
            break
        eff = 100.0 - price_c                 # effective NO cost, cents
        if limit_c is not None and eff > limit_c:
            break
        take = min(int(qty), target - filled)
        if take <= 0:
            continue
        cost_c += take * eff
        filled += take
    if filled == 0:
        return 0, 0.0
    return filled, (cost_c / filled) / 100.0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", default="2026-09-01")
    ap.add_argument("--end", default="2026-09-21")
    args = ap.parse_args()

    days = []
    d0 = dt.date.fromisoformat(args.start)
    d1 = dt.date.fromisoformat(args.end)
    while d0 <= d1:
        p = Path(f"recordings/books_{d0}.jsonl.gz")
        if p.exists():
            days.append(str(p))
        d0 += dt.timedelta(days=1)
    print(f"  {len(days)} book days\n", flush=True)

    rows = []
    for p in days:
        for r in tolerant_jsonl_gz(p):
            tk = r.get("tk") or ""
            band = band_from_ticker(tk)
            if band is None or not r.get("spot"):
                continue
            hours = float(r.get("h") or 0.0)
            if not (C.BOUNDARY_NO_HOURS_MIN <= hours <= C.BOUNDARY_NO_HOURS_MAX):
                continue
            yb, nb = top_of_book(r.get("yes")), top_of_book(r.get("no"))
            if not (0.0 < yb < 1.0) or not (0.0 < nb < 1.0):
                continue
            yes_ask = 1.0 - nb
            if not (C.BOUNDARY_NO_YES_ASK_MIN <= yes_ask <= C.BOUNDARY_NO_YES_ASK_MAX):
                continue
            no_cost = 1.0 - yb                 # what the signal would pay
            lo, hi = band
            spot = float(r["spot"])
            otm = (spot - lo) if spot < lo else ((hi - spot) if spot >= hi else 0.0)
            if not (C.BOUNDARY_NO_OTM_MIN <= otm <= C.BOUNDARY_NO_OTM_MAX):
                continue
            rows.append((r.get("yes"), no_cost))
        print(f"    {Path(p).stem}  -> {len(rows):,} qualifying snapshots", flush=True)

    if not rows:
        raise SystemExit("  no qualifying snapshots")

    print(f"\n  {len(rows):,} snapshots inside the live price/time/distance gates\n")
    print(f"  {'size':>6}{'notional':>11}{'filled %':>10}{'avg fill':>10}"
          f"{'slippage':>10}{'fee %':>8}{'unfillable':>12}")
    base = None
    for size in SIZES:
        fills, pxs, short = [], [], 0
        for levels, no_cost in rows:
            f, px = walk(levels, size, no_cost * 100)
            if f == 0:
                short += 1
                continue
            fills.append(f / size)
            pxs.append(px)
            if f < size:
                short += 1
        if not pxs:
            print(f"  {size:>6}   never fills")
            continue
        avg = float(np.mean(pxs))
        if base is None:
            base = avg
        fee_pct = np.mean([taker_fee(size, p) / (size * p) for p in pxs])
        print(f"  {size:>6}{size*avg:>11.0f}{100*np.mean(fills):>9.0f}%{avg:>10.4f}"
              f"{100*(avg-base)/base:>+9.2f}%{100*fee_pct:>7.2f}%"
              f"{100*short/len(rows):>11.0f}%")

    print(f"\n  'unfillable' = share of snapshots where the book could not supply")
    print(f"  the full size within the signal's own limit price. Those are not a")
    print(f"  worse fill — they are no trade, or a partial one.")


if __name__ == "__main__":
    main()
