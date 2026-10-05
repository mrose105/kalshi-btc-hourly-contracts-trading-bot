"""Why does the paired wing keep getting declined, and by which gate?

The live log prints `🪽 wing declined <ticker> ask=$X true=Y% edge=Z` and stops
there. It names the ask and the edge but NOT the gate that refused, so a decline
on depth and a decline on edge read identically. They need completely different
responses, so the log cannot drive a decision.

WHAT THIS DOES. For every tick where a BOUNDARY_NO candidate would fire, selects
the wing exactly as wing.toward_spot does (the band spot is currently INSIDE),
re-prices it off the recorded order book, and runs Portfolio.buy's gates IN THE
SAME ORDER, recording which one refuses first:

    1 no_wing        no occupied band on the ladder at all
    2 quote          ask<=0, bid<=0, ask<=bid, or ask > MAX_ASK
    3 spread         > MAX_SPREAD, or > MAX_SPREAD_PCT of ask
    4 edge           true_prob - ask < MIN_EDGE
    5 depth          _walk_book fills 0 at the limit  -> "BUY no depth"
    PASS             would have been bought

PORTFOLIO-STATE GATES ARE NOT MODELLED: `ticker in positions`, MAX_POSITIONS,
and the cash/budget test all depend on what is already held, which this does not
track. They are counted live but cannot be attributed here, so the rates below
are "of attempts that reached the price gates". An earlier pass at this question
blamed MAX_POSITIONS from a broken open-position count and was wrong; that is
why those gates are excluded rather than guessed at.

THE KEY ARITHMETIC. Buying YES matches resting NO bids at an effective price of
(1 - no_price), against a limit of the quoted ask. So filling a $0.40 ask needs
NO bids resting at >= $0.60. But yes_ask = 1 - best_no_bid BY DEFINITION, so a
ladder quoting $0.40 should have $0.60 resting. When it does not, the ladder ask
is stale — the same one-directional staleness book_drop_rate.py measured on the
NO leg, landing on the wing instead.

Usage:
    python3 wing_decline_rate.py --start 2026-09-10 --end 2026-09-26
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import io
import sys
from collections import Counter
from pathlib import Path

import numpy as np

FLOORS = (0.0125, 0.010, 0.0075, 0.005, 0.0025, 0.0)

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot import config as C
from kalshi_btc_bot import wing as wing_mod
from kalshi_btc_bot.model import DistModel
from kalshi_btc_bot.portfolio import Portfolio
from kalshi_btc_bot.signals import SignalEngine

from boundary_no_quote_replay import (
    join_regimes, normalize_universe, tolerant_jsonl_gz,
)
from no_exit_replay import BookStore, daterange_paths


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--start", default="2026-09-10")
    ap.add_argument("--end", default="2026-09-26")
    args = ap.parse_args()

    dist = DistModel()
    engine = SignalEngine(dist, use_market_posterior=True)
    sink = io.StringIO()

    why = Counter()
    n_fire = 0
    edges = []
    admit = {f: [] for f in FLOORS}
    ask_gap, need_no, have_no = [], [], []
    depth_detail = []
    seen_wing, seen_pass = set(), set()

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
            n_fire += 1
            no_leg = cands[0]

            with contextlib.redirect_stdout(sink):
                w = wing_mod.toward_spot(lad, no_leg, float(spot), regime)
            if w is None:
                why["1 no_wing (no occupied band)"] += 1
                continue
            seen_wing.add(w["ticker"])

            ask, bid = float(w.get("ask") or 0), float(w.get("bid") or 0)
            if ask <= 0 or bid <= 0 or ask <= bid or ask > C.MAX_ASK:
                why["2 quote (ask<=0/bid<=0/crossed/>MAX_ASK)"] += 1
                continue
            spread = ask - bid
            if round(spread, 9) > C.MAX_SPREAD or round(spread / ask, 9) > C.MAX_SPREAD_PCT:
                why["3 spread"] += 1
                continue
            with contextlib.redirect_stdout(sink):
                tp = dist.posterior_prob(w, float(spot), float(vol),
                                         w.get("hours", 0.0), regime,
                                         bid=bid, ask=ask)["true_prob"]
            edge = tp - ask
            edges.append(edge)
            floor = C.WING_MIN_EDGE if C.WING_MIN_EDGE is not None else C.MIN_EDGE
            if edge < floor:
                why["4 edge (true - ask < MIN_EDGE)"] += 1
                # What a looser floor would admit, and what its edge was.
                for f in FLOORS:
                    if edge >= f:
                        admit[f].append(edge)
                continue

            # DEPTH, exactly as buy() tests it.
            bk, _stale = store.at(w["ticker"], now.timestamp())
            no_levels = (bk or {}).get("no") or []
            filled, _px = Portfolio._walk_book(
                no_levels, 10, transform=lambda p: 100 - p,
                limit_price_c=ask * 100)
            best_no = 0.0
            for l in no_levels:
                try:
                    best_no = max(best_no, float(
                        l[0] if isinstance(l, (list, tuple)) else l.get("price")))
                except Exception:
                    pass
            if filled <= 0:
                why["5 depth (BUY no depth)"] += 1
                if best_no > 0:
                    ask_gap.append((1.0 - best_no / 100.0) - ask)
                    need_no.append(1.0 - ask)
                    have_no.append(best_no / 100.0)
                depth_detail.append((ask, best_no / 100.0, len(no_levels)))
            else:
                why["PASS (would buy)"] += 1
                seen_pass.add(w["ticker"])

    print(f"\n{'='*66}\n  WING DECLINE ATTRIBUTION  {args.start} -> {args.end}\n{'-'*66}")
    print(f"  Ticks where a BOUNDARY_NO candidate existed: {n_fire:,}")
    tot = sum(why.values())
    for k in sorted(why):
        print(f"    {k:<42}{why[k]:>7,}  ({100*why[k]/max(1,tot):5.1f}%)")
    reached = tot - why["1 no_wing (no occupied band)"]
    if reached:
        print(f"\n  Of {reached:,} attempts that FOUND a wing band:")
        for k in sorted(k for k in why if not k.startswith("1 ")):
            print(f"    {k:<42}{why[k]:>7,}  ({100*why[k]/reached:5.1f}%)")
    print(f"\n  Distinct wing contracts seen: {len(seen_wing):,}   "
          f"ever buyable: {len(seen_pass):,}")
    if ask_gap:
        g, nd, hv = np.array(ask_gap), np.array(need_no), np.array(have_no)
        print(f"\n  ON DEPTH DECLINES — what the book actually held")
        print(f"    quoted YES ask      mean ${np.mean([d[0] for d in depth_detail]):.3f}")
        print(f"    NO bid NEEDED       mean ${nd.mean():.3f}  (= 1 - ask)")
        print(f"    best NO bid PRESENT mean ${hv.mean():.3f}  "
              f"median ${np.median(hv):.3f}  max ${hv.max():.3f}")
        print(f"    => effective YES cost mean ${(1-hv).mean():.3f} "
              f"vs a ${np.mean([d[0] for d in depth_detail]):.3f} limit")
        print(f"    book-implied ask MINUS ladder ask: mean {g.mean():+.3f}  "
              f"median {np.median(g):+.3f}")
        empty = sum(1 for d in depth_detail if d[2] == 0)
        print(f"    declines with a COMPLETELY EMPTY NO book: {empty:,}"
              f"  ({100*empty/len(depth_detail):.0f}%)")
    if edges:
        e = np.array(edges)
        print(f"\n  WING EDGE AT THE MOMENT OF EVALUATION (n={len(e)})")
        print(f"    median {np.median(e):+.4f}   mean {e.mean():+.4f}   "
              f"p90 {np.percentile(e,90):+.4f}")
        print(f"\n  WHAT A LOOSER FLOOR WOULD ADMIT (current floor "
              f"{C.WING_MIN_EDGE if C.WING_MIN_EDGE is not None else C.MIN_EDGE:.4f})")
        print(f"    {'floor':>8}{'extra wings':>14}{'their mean edge':>18}"
              f"{'net after -1.4c':>18}")
        for f in FLOORS:
            a = admit[f]
            if not a:
                print(f"    {f:>8.4f}{0:>14}{'-':>18}{'-':>18}")
                continue
            m = float(np.mean(a))
            # The wing's measured NET is -1.4c at the quoted price, against a
            # gross of +0.5c. An admitted wing's net is its gross edge minus the
            # 1.9c wedge between those two.
            print(f"    {f:>8.4f}{len(a):>14}{m:>+18.4f}{m-0.019:>+18.4f}")
    print(f"{'='*66}")


if __name__ == "__main__":
    main()
