"""How many contracts can actually be bought at our own limit?

"Is there depth to enter?" is a size question, and every other tool here has
answered a PRICE question. book_drop_rate.py measures how often the ladder quote
is stale; wing_decline_rate.py measures which gate refuses. Neither says how many
contracts are standing there when the price IS acceptable.

WHAT THIS MEASURES. For every BOUNDARY_NO candidate that survives the book
validation (so the price is real), walks the recorded book exactly as buy_no
does — yes_levels, transform (100 - p), limit = no_cost * 100 — and asks for
progressively larger sizes to find the point where the fill stops being complete.

Buying NO matches resting YES bids at an effective NO price of (1 - yes_price),
so the limit binds against the TOP of the YES book and size comes from however
many levels sit at or above it.

REPORTED AT THE LIMIT WE ACTUALLY USE, and at wider ones. Depth is a function of
price: there is always size somewhere worse. The question is how much is
available without paying more, which is the only version that matters for a
strategy whose entire margin is smaller than one tick.

Usage:
    python3 entry_capacity.py --start 2026-09-20 --end 2026-09-26
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import io
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot import config as C
from kalshi_btc_bot.model import DistModel
from kalshi_btc_bot.portfolio import Portfolio
from kalshi_btc_bot.signals import SignalEngine

from boundary_no_quote_replay import (
    join_regimes, normalize_universe, tolerant_jsonl_gz,
)
from no_exit_replay import BookStore, daterange_paths

SIZES = (1, 5, 10, 25, 50, 100, 250, 500)
SLIPS = (0.00, 0.01, 0.02, 0.03)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--start", default="2026-09-20")
    ap.add_argument("--end", default="2026-09-26")
    args = ap.parse_args()

    dist = DistModel()
    engine = SignalEngine(dist, use_market_posterior=True)
    sink = io.StringIO()

    full = {s: 0 for s in SIZES}
    maxfill, notional, at_limit = [], [], 0
    slip_fill = {s: [] for s in SLIPS}
    n = 0

    def _day(p): return Path(p).stem.split("_")[1][:10]
    by_u = {_day(p): p for p in daterange_paths("universe", args.start, args.end)}
    by_b = {_day(p): p for p in daterange_paths("books", args.start, args.end)}
    by_q = {_day(p): p for p in daterange_paths("quotes", args.start, args.end)}

    for day in sorted(by_u):
        if day not in by_b or day not in by_q:
            continue
        store = BookStore()
        store.load_day(by_b[day])
        rows = tolerant_jsonl_gz(by_u[day]);  rows.sort(key=lambda r: r.get("t", ""))
        qrows = tolerant_jsonl_gz(by_q[day]); qrows.sort(key=lambda r: r.get("t", ""))
        joined = join_regimes(rows, qrows, tolerance_secs=5)
        del rows, qrows
        print(f"    {day}  {len(joined):,} ticks", flush=True)
        seen_tick = set()

        for row in joined:
            try:
                now = dt.datetime.fromisoformat(row["t"])
            except Exception:
                continue
            rg = row.get("rg") or {}
            spot, vol = row.get("spot"), rg.get("v")
            if spot is None or not vol:
                continue
            regime = {"regime": rg.get("r"), "direction": rg.get("d"),
                      "vol": vol, "zscore": rg.get("z") or 0.0,
                      "mom": rg.get("m") or 0.0}
            lad = normalize_universe(row, now)
            with contextlib.redirect_stdout(sink):
                cands = engine.find_boundary_no(
                    float(spot), float(vol), regime, lad, {},
                    real_cash=500.0, start_total=500.0, all_matches=True)
            if not cands:
                continue
            c = cands[0]
            bk, _ = store.at(c["ticker"], now.timestamp())
            yl = (bk or {}).get("yes") or []
            if not yl:
                continue
            # Re-price off the book, same as app.py's validation, so we only
            # measure size where the PRICE is genuinely there.
            best_yes = max((float(l[0] if isinstance(l, (list, tuple))
                                  else l.get("price")) for l in yl), default=0)
            if best_yes <= 0:
                continue
            bb = best_yes / 100.0
            tp = c["true_prob"]
            r = (bb / tp) if tp > 0 else 0.0
            ne = (1.0 - tp) - (1.0 - bb)
            if r < C.BOUNDARY_NO_OVERPRICING_MIN or ne < C.BOUNDARY_NO_MIN_NET_EDGE:
                continue
            # One sample per contract per minute: consecutive 2s ticks re-propose
            # the same book and would make a handful of moments look like depth.
            key = (c["ticker"], now.replace(second=0, microsecond=0))
            if key in seen_tick:
                continue
            seen_tick.add(key)
            n += 1

            no_cost = 1.0 - bb
            got = 0
            for s in SIZES:
                f, _px = Portfolio._walk_book(
                    yl, s, transform=lambda p: 100 - p,
                    limit_price_c=no_cost * 100)
                if f >= s:
                    full[s] += 1
                    got = s
            maxfill.append(got)
            notional.append(got * no_cost)
            if got >= 1:
                at_limit += 1
            for sl in SLIPS:
                f, _px = Portfolio._walk_book(
                    yl, 500, transform=lambda p: 100 - p,
                    limit_price_c=(no_cost + sl) * 100)
                slip_fill[sl].append(f)

    print(f"\n{'='*66}\n  ENTRY CAPACITY AT OUR OWN LIMIT  {args.start} -> {args.end}\n{'-'*66}")
    print(f"  Priced-good entry moments sampled: {n:,}  (1 per contract per minute)")
    if not n:
        print("  nothing to measure"); return
    print(f"  At least 1 contract fills: {at_limit:,}  ({100*at_limit/n:.1f}%)")
    print(f"\n  {'size':>6}{'moments filling it FULLY':>28}")
    for s in SIZES:
        print(f"  {s:>6}{full[s]:>14,}  ({100*full[s]/n:5.1f}%)")
    mf = np.array(maxfill)
    print(f"\n  Largest FULL fill available at our limit")
    print(f"    median {int(np.median(mf))}   mean {mf.mean():.0f}   "
          f"p25 {int(np.percentile(mf,25))}   p75 {int(np.percentile(mf,75))}   "
          f"max {mf.max()}")
    nt = np.array(notional)
    print(f"    as notional: median ${np.median(nt):.0f}   mean ${nt.mean():.0f}"
          f"   p75 ${np.percentile(nt,75):.0f}")
    print(f"\n  TOTAL contracts available if we pay up (walking to 500)")
    print(f"  {'extra':>7}{'median':>9}{'mean':>9}{'p75':>8}")
    for sl in SLIPS:
        a = np.array(slip_fill[sl])
        print(f"  +{sl*100:>4.0f}c{int(np.median(a)):>9}{a.mean():>9.0f}"
              f"{int(np.percentile(a,75)):>8}")
    print(f"{'='*66}")


if __name__ == "__main__":
    main()
