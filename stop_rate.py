"""How often would the NO stop actually ARM — under the old gates and the new ones?

NO_STOP_CONFIRM_SECS is the largest measured effect in this repo
(+0.2049/contract, 34 of 34 trades improved) and it has never fired live. The
gates were widened on 2026-09-08 to make it observable. This answers whether
that will be enough, and how long the wait is.

Method: reconstruct each entry from the `books` stream — real resting levels
every ~5s — then walk the position FORWARD tick by tick and ask whether the NO
mark ever falls NO_STOP below the entry. That is a max-adverse-excursion
question, which settlement studies cannot answer: a trade can settle a winner
and still have breached -40% on the way, and it is the breach that arms the stop.

PRICES ARE THE ONES YOU COULD TRANSACT AT. Entry cost is 1 - yes_bid (buying NO
lifts a resting YES bid). The running mark is 1 - yes_ask, which is what selling
the NO back would fetch. Both sides of a Kalshi book are bids, so yes_ask is
derived as 1 - (best NO bid).

ONE ENTRY PER TICKER, at the first qualifying moment, which is what the live bot
does — re-entry is blocked by cooldown and by the position itself.

Run:
  python3 stop_rate.py --start 2026-08-25 --end 2026-09-07
"""
import argparse
import bisect
import datetime as dt
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot import config as C
from kalshi_btc_bot.contracts import otm_distance
from kalshi_btc_bot.model import DistModel

from wing_calibration import daterange
from boundary_no_quote_replay import tolerant_jsonl_gz
from books_rebuild import top_of_book, band_from_ticker

_MODEL = DistModel()

# (label, zscore_min, hours_min, hours_max, ask_min, ask_max)
GATES = [
    ("old (pre 09-08)", 1.40, 0.08, 0.30, 0.10, 0.30),
    ("new (widened)",   1.00, 0.05, 0.80, 0.10, 0.30),
    ("new, no z gate",  0.00, 0.05, 0.80, 0.10, 0.30),
]


def regime_series(qs):
    ts, vs = [], []
    for p in qs:
        for r in tolerant_jsonl_gz(p):
            rg = r.get("rg")
            if not rg:
                continue
            try:
                ts.append(dt.datetime.fromisoformat(r["t"]).timestamp())
            except Exception:
                continue
            vs.append(rg)
    o = np.argsort(np.asarray(ts))
    return list(np.asarray(ts)[o]), [vs[i] for i in o]


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", default="2026-08-25")
    ap.add_argument("--end", default="2026-09-07")
    args = ap.parse_args()

    qs = daterange("quotes", args.start, args.end)
    bks = daterange("books", args.start, args.end)
    if not bks:
        raise SystemExit("no books recordings in range")
    reg_t, reg_v = regime_series(qs)
    print(f"  {len(reg_t):,} regime observations, {len(bks)} book days\n", flush=True)

    # entries[gate_label] = list of dicts
    entries = defaultdict(list)

    for bp in bks:
        day = Path(bp).stem.split("_")[1][:10]
        rows = tolerant_jsonl_gz(bp)
        by_tk = defaultdict(list)
        for r in rows:
            tk = r.get("tk") or ""
            if not tk or not r.get("spot"):
                continue
            yb, nb = top_of_book(r.get("yes")), top_of_book(r.get("no"))
            if not (0.0 < yb < 1.0) or not (0.0 < nb < 1.0):
                continue
            ya = 1.0 - nb
            if ya <= yb:
                continue
            try:
                t = dt.datetime.fromisoformat(r["t"]).timestamp()
            except Exception:
                continue
            by_tk[tk].append((t, yb, ya, float(r.get("h") or 0.0),
                              float(r["spot"])))
        del rows

        for tk, path in by_tk.items():
            band = band_from_ticker(tk)
            if band is None or len(path) < 5:
                continue
            path.sort()
            lo, hi = band
            contract = {"type": "RANGE", "low": lo, "high": hi,
                        "strike": 0.5 * (lo + hi)}
            for label, zmin, hlo, hhi, amin, amax in GATES:
                entry = None
                for i, (t, yb, ya, h, spot) in enumerate(path):
                    if not (hlo <= h <= hhi) or not (amin <= ya <= amax):
                        continue
                    j = bisect.bisect_right(reg_t, t) - 1
                    if j < 0 or t - reg_t[j] > 10.0:
                        continue
                    rg = reg_v[j]
                    if (rg.get("r") not in ("RANGING", "REVERTING")
                            or abs(float(rg.get("z") or 0)) < zmin):
                        continue
                    vol = float(rg.get("v") or 0)
                    if vol <= 0:
                        continue
                    o = otm_distance(contract, spot)
                    if not (C.BOUNDARY_NO_OTM_MIN <= o <= C.BOUNDARY_NO_OTM_MAX):
                        continue
                    regime = {"regime": rg.get("r"), "zscore": float(rg.get("z") or 0),
                              "mom": float(rg.get("m") or 0), "vol_regime": "NORMAL",
                              "direction": rg.get("d") or "",
                              "vol_compression": bool(rg.get("vc"))}
                    tp = _MODEL.true_prob(contract, spot, vol, h, regime)
                    if tp <= 0:
                        continue
                    ratio = yb / tp
                    ne = (1.0 - tp) - (1.0 - yb)
                    if (ratio < C.BOUNDARY_NO_OVERPRICING_MIN
                            or ne < C.BOUNDARY_NO_MIN_NET_EDGE):
                        continue
                    entry = (i, t, 1.0 - yb)      # index, time, NO cost
                    break
                if entry is None:
                    continue
                i0, t0, cost = entry
                # Walk forward: mark = 1 - yes_ask is what selling NO fetches.
                worst = 0.0
                armed_at = None
                for (t, yb, ya, h, spot) in path[i0 + 1:]:
                    mark = 1.0 - ya
                    pnl = (mark - cost) / cost if cost > 0 else 0.0
                    worst = min(worst, pnl)
                    if armed_at is None and pnl <= -C.NO_STOP:
                        armed_at = (t - t0) / 60.0
                entries[label].append({"day": day, "tk": tk, "cost": cost,
                                       "mae": worst, "armed": armed_at})
        print(f"    {day}  " + "  ".join(
            f"{lb.split()[0]}:{len(entries[lb])}" for lb, *_ in GATES), flush=True)

    nd = len({e["day"] for v in entries.values() for e in v}) or 1
    print(f"\n  {nd} days\n")
    print(f"  {'gate set':<20}{'entries':>9}{'per day':>9}{'armed':>8}"
          f"{'arm rate':>10}{'armed/day':>11}{'median MAE':>12}")
    for label, *_ in GATES:
        v = entries[label]
        if not v:
            print(f"  {label:<20}{0:>9}"); continue
        arm = [e for e in v if e["armed"] is not None]
        mae = np.median([e["mae"] for e in v])
        print(f"  {label:<20}{len(v):>9}{len(v)/nd:>9.1f}{len(arm):>8}"
              f"{100*len(arm)/len(v):>9.0f}%{len(arm)/nd:>11.2f}{mae:>11.1%}")
    print()
    for label, *_ in GATES:
        arm = [e["armed"] for e in entries[label] if e["armed"] is not None]
        if len(arm) < 3:
            continue
        a = np.array(arm)
        print(f"  {label}: time from entry to arming — "
              f"median {np.median(a):.1f}m, p10 {np.percentile(a,10):.1f}m, "
              f"p90 {np.percentile(a,90):.1f}m")
    print(f"\n  A stop must ARM before the delay can be tested. 'armed/day' is the "
          f"rate\n  that matters: ~10 armings is enough to see whether the +2m "
          f"price holds.")


if __name__ == "__main__":
    main()
