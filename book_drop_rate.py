"""How often does the book-validation gate kill a BOUNDARY_NO candidate?

The live dashboard's `📕 N candidate(s) dropped on the book` line UNDERCOUNTS.
app.py only emits it when `_dropped and not _checked` — when EVERY candidate
died. A scan where two of three dropped and one survived prints nothing, and
that is the common case. So the log cannot answer "what fraction of candidates
are phantom", which is the number that decides whether the entry rate is limited
by the gates we tuned or by depth that was never there.

WHAT THIS REPLAYS. app.py's validation block verbatim: take the top
BOUNDARY_NO_MAX_ATTEMPTS candidates, re-price each off the recorded order book,
recompute `overprice_r = book_bid / true_prob` and
`net_edge = (1-true_prob) - (1-book_bid)`, and drop the ones that now fail
BOUNDARY_NO_OVERPRICING_MIN or BOUNDARY_NO_MIN_NET_EDGE. A candidate with no
recorded book is KEPT, exactly as live keeps it — and counted separately, since
"kept because we could not check" is not the same as "kept because it passed".

WHY THE RECORDED BOOK IS THE RIGHT YARDSTICK. Both sides come from the same
recordings at the same instant: `universe` carries the ladder's top-of-book,
`books` carries real resting depth every RECORD_BOOK_INTERVAL. The book is up to
that interval stale, which biases toward UNDERSTATING disagreement, not
overstating it — a stale book is more likely to still agree with a stale ladder.

Usage:
    python3 book_drop_rate.py --start 2026-09-15 --end 2026-09-26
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

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot import config as C
from kalshi_btc_bot.model import DistModel
from kalshi_btc_bot.signals import SignalEngine

from boundary_no_quote_replay import (
    join_regimes, normalize_universe, tolerant_jsonl_gz,
)
from no_exit_replay import BookStore, daterange_paths

UTC = dt.timezone.utc


def book_bid(store: BookStore, ticker: str, when: float):
    """Best resting YES bid, in dollars, or None when nothing is recorded.

    Mirrors Portfolio.book_quote: a one-sided or empty book is not a quote.
    """
    bk, _stale = store.at(ticker, when)      # at() returns (book, staleness)
    if not bk:
        return None
    lv = bk.get("yes") or []
    best = 0.0
    for l in lv:
        try:
            p = float(l[0] if isinstance(l, (list, tuple)) else l.get("price"))
        except Exception:
            continue
        best = max(best, p)
    return (best / 100.0) if best > 0 else None


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--start", default="2026-09-15")
    ap.add_argument("--end", default="2026-09-26")
    args = ap.parse_args()

    dist = DistModel()
    # Same construction as no_exit_replay: the market posterior is what
    # live uses, and true_prob feeds both gate tests below.
    engine = SignalEngine(dist, use_market_posterior=True)
    cap = max(1, getattr(C, "BOUNDARY_NO_MAX_ATTEMPTS", 3))
    sink = io.StringIO()

    n_scans = n_cand = n_nobook = n_drop = n_keep = 0
    scans_all_dropped = scans_some_dropped = 0
    gaps, drop_gaps = [], []
    why = Counter()
    # Consecutive 2s scans re-propose the SAME contract, so a per-scan count is
    # not an opportunity count. Track distinct tickers to say anything about how
    # much this limits the entry RATE.
    seen_any, seen_kept = set(), set()

    def _day(p): return Path(p).stem.split("_")[1][:10]
    by_u = {_day(p): p for p in daterange_paths("universe", args.start, args.end)}
    by_b = {_day(p): p for p in daterange_paths("books", args.start, args.end)}
    by_q = {_day(p): p for p in daterange_paths("quotes", args.start, args.end)}

    for day in sorted(by_u):
        if day not in by_b or day not in by_q:
            continue                      # need all three to compare
        store = BookStore()               # one day at a time: 40 days OOMs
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
            n_scans += 1
            t = now.timestamp()
            d_here = k_here = 0
            for c in cands[:cap]:
                n_cand += 1
                bb = book_bid(store, c["ticker"], t)
                if bb is None:
                    n_nobook += 1
                    continue
                gaps.append(c["bid"] - bb)
                seen_any.add(c["ticker"])
                tp = c["true_prob"]
                r = (bb / tp) if tp > 0 else 0.0
                ne = (1.0 - tp) - (1.0 - bb)
                bad_r = r < C.BOUNDARY_NO_OVERPRICING_MIN
                bad_e = ne < C.BOUNDARY_NO_MIN_NET_EDGE
                if bad_r or bad_e:
                    n_drop += 1
                    d_here += 1
                    drop_gaps.append(c["bid"] - bb)
                    why["both" if (bad_r and bad_e) else
                        ("ratio" if bad_r else "net_edge")] += 1
                else:
                    n_keep += 1
                    k_here += 1
                    seen_kept.add(c["ticker"])
            if d_here and not k_here:
                scans_all_dropped += 1
            elif d_here:
                scans_some_dropped += 1

    checked = n_drop + n_keep
    print(f"\n{'='*64}\n  BOOK-VALIDATION DROP RATE  {args.start} -> {args.end}\n{'-'*64}")
    print(f"  Scans with >=1 candidate:   {n_scans:,}")
    print(f"  Candidates examined:        {n_cand:,}  (top {cap} per scan)")
    print(f"    no recorded book (KEPT):  {n_nobook:,}  ({100*n_nobook/max(1,n_cand):.1f}%)")
    print(f"    actually checked:         {checked:,}")
    if checked:
        print(f"      DROPPED:                {n_drop:,}  ({100*n_drop/checked:.1f}% of checked)")
        print(f"      survived:               {n_keep:,}  ({100*n_keep/checked:.1f}%)")
        print(f"    reason: " + "  ".join(f"{k}={v:,}" for k, v in why.most_common()))
    print(f"\n  Scans where EVERY candidate died: {scans_all_dropped:,}"
          f"   (the only case the live log prints)")
    print(f"  Scans where SOME died (silent):   {scans_some_dropped:,}")
    seen = scans_all_dropped + scans_some_dropped
    if seen:
        print(f"  -> the log reports {100*scans_all_dropped/seen:.0f}% of scans "
              f"that lost a candidate")
    if gaps:
        g = np.array(gaps)
        print(f"\n  LADDER BID minus BOOK BID, all checked candidates")
        print(f"    mean {g.mean():+.4f}  median {np.median(g):+.4f}  "
              f"p90 {np.percentile(g,90):+.4f}  max {g.max():+.4f}")
        print(f"    ladder quoted ABOVE the book: {100*(g>0).mean():.1f}% of the time")
        print(f"    agreed exactly:               {100*(g==0).mean():.1f}%")
    if drop_gaps:
        d = np.array(drop_gaps)
        print(f"  Among DROPPED candidates: mean gap {d.mean():+.4f}, "
              f"median {np.median(d):+.4f}")
    print(f"\n  DISTINCT CONTRACTS (a scan count is not an opportunity count)")
    print(f"    ever proposed:            {len(seen_any):,}")
    print(f"    ever survived the book:   {len(seen_kept):,}  "
          f"({100*len(seen_kept)/max(1,len(seen_any)):.0f}%)")
    print(f"    killed outright:          {len(seen_any)-len(seen_kept):,}")
    print(f"{'='*64}")


if __name__ == "__main__":
    main()
