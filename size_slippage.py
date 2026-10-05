"""Can this strategy carry $1,000+ positions? Measured as slippage, not fill rate.

"Does it fill" is the wrong test. Walking deeper into the book always fills
eventually — at a worse price. The strategy's whole gross edge is ~1.66% of
notional, and ONE CENT of slippage on a $0.78 contract is 1.28% of notional. So
size is limited by the price you pay to get it, long before it is limited by
whether depth exists at all.

WHAT THIS MEASURES. For every BOUNDARY_NO candidate whose price survives book
validation, walks the recorded book exactly as buy_no does, for a series of
TARGET NOTIONALS. For each it reports:

    fill%      how much of the target actually fills, at ANY price in the book
    slip       volume-weighted fill price minus the top-of-book price, in cents
    slip%      that slippage as a share of notional -- directly comparable to
               the 1.66% gross edge, because both are per-dollar-traded
    net edge   1.66% gross minus fees minus slippage

NO LIMIT PRICE IS APPLIED HERE, deliberately. entry_capacity.py already answered
"how much fills at our limit" (median 100 contracts / $84). This answers the
different question of what it would COST to insist on a given size, which is what
decides whether scaling is possible at all.

THE BOOK IS A SNAPSHOT AND THIS IS THE OPTIMISTIC CASE. It assumes our own order
does not move the market, that every resting contract is available to us, and
that queue position does not matter. All three are false in our favour, so the
real cost of size is HIGHER than reported.

Usage:
    python3 size_slippage.py --start 2026-09-10 --end 2026-09-26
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
from kalshi_btc_bot.fees import taker_fee
from kalshi_btc_bot.model import DistModel
from kalshi_btc_bot.portfolio import Portfolio
from kalshi_btc_bot.signals import SignalEngine

from boundary_no_quote_replay import (
    join_regimes, normalize_universe, tolerant_jsonl_gz,
)
from no_exit_replay import BookStore, daterange_paths

TARGETS = (85, 250, 500, 1000, 2000, 5000)
GROSS_EDGE_PCT = 1.66          # measured gross edge, % of notional


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--start", default="2026-09-10")
    ap.add_argument("--end", default="2026-09-26")
    args = ap.parse_args()

    dist = DistModel()
    engine = SignalEngine(dist, use_market_posterior=True)
    sink = io.StringIO()

    res = {t: {"fillpct": [], "slip": [], "slippct": [], "full": 0} for t in TARGETS}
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
        seen = set()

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
            best_yes = max((float(l[0] if isinstance(l, (list, tuple))
                                  else l.get("price")) for l in yl), default=0)
            if best_yes <= 0:
                continue
            bb = best_yes / 100.0
            tp = c["true_prob"]
            if ((bb / tp if tp > 0 else 0) < C.BOUNDARY_NO_OVERPRICING_MIN
                    or (1.0 - tp) - (1.0 - bb) < C.BOUNDARY_NO_MIN_NET_EDGE):
                continue
            key = (c["ticker"], now.replace(second=0, microsecond=0))
            if key in seen:
                continue
            seen.add(key)
            n += 1

            top = 1.0 - bb                       # best NO price available
            for tgt in TARGETS:
                want = max(1, int(round(tgt / top)))
                # No limit: walk as deep as the book goes.
                filled, px = Portfolio._walk_book(
                    yl, want, transform=lambda p: 100 - p)
                if filled <= 0:
                    res[tgt]["fillpct"].append(0.0)
                    continue
                res[tgt]["fillpct"].append(100.0 * filled / want)
                if filled >= want:
                    res[tgt]["full"] += 1
                res[tgt]["slip"].append((px - top) * 100)      # cents
                res[tgt]["slippct"].append(100.0 * (px - top) / top)

    print(f"\n{'='*74}\n  SIZE vs SLIPPAGE  {args.start} -> {args.end}\n{'-'*74}")
    print(f"  {n:,} priced-good entry moments (1 per contract per minute)")
    print(f"  gross edge {GROSS_EDGE_PCT:.2f}% of notional; maker-exit fee rate "
          f"~1.36%, all-taker ~2.51%\n")
    print(f"  {'target':>8}{'contracts':>11}{'fills':>8}{'fill%':>8}"
          f"{'slip':>8}{'slip%':>8}{'net @maker':>12}{'net @taker':>12}")
    for tgt in TARGETS:
        fp = np.array(res[tgt]["fillpct"]) if res[tgt]["fillpct"] else np.array([0.0])
        sl = np.array(res[tgt]["slip"]) if res[tgt]["slip"] else np.array([0.0])
        sp = np.array(res[tgt]["slippct"]) if res[tgt]["slippct"] else np.array([0.0])
        full = 100.0 * res[tgt]["full"] / max(1, n)
        med_sp = float(np.median(sp))
        print(f"  ${tgt:>7,}{int(round(tgt/0.78)):>11,}{full:>7.0f}%"
              f"{np.median(fp):>7.0f}%{np.median(sl):>7.2f}c{med_sp:>7.2f}%"
              f"{GROSS_EDGE_PCT - 1.36 - med_sp:>+11.2f}%"
              f"{GROSS_EDGE_PCT - 2.51 - med_sp:>+11.2f}%")
    print(f"\n  'fills' = share of moments where the FULL target was available at any")
    print(f"  price. 'slip' = volume-weighted fill minus top of book. net = gross")
    print(f"  edge minus the fee rate minus slippage, all as % of notional.")
    print(f"\n  OPTIMISTIC BY CONSTRUCTION: assumes our order does not move the")
    print(f"  market, every resting contract is reachable, and queue position does")
    print(f"  not matter. All three are false in our favour.")
    print(f"{'='*74}")


if __name__ == "__main__":
    main()
