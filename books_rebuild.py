"""Re-measure the NO strategy against RESTING ORDERS, not the feed that lags them.

Every settlement study in this repo — thesis_bakeoff, the gate sweeps,
wing_calibration — prices entries from the `bid` recorded in the `universe`
stream. That value comes from Kalshi's bulk /markets endpoint, and it LAGS the
order book.

Measured 2026-09-03, twelve three-way samples 0.1-0.2s apart: the book agreed
with /markets/<ticker> 7/12 and with bulk /markets 1/12, gaps up to 5c. On
B81450 at 23:52 UTC the bulk feed held a 0.16 YES bid for ~30 seconds while the
best resting YES bid was 0.06-0.08.

WHY THAT BIASES EVERYTHING ONE WAY. Buying NO costs 1 - yes_bid. A stale-HIGH
bid makes the entry look CHEAPER than it was, so every net/$1 figure computed
from the ladder is optimistic — not noisy, optimistic. It also inflates
overprice_r = yes_bid / true_prob, so the gate appears to select contracts it
could not actually have bought at those prices.

This rebuilds the measurement from the `books` stream, which records the real
resting levels every ~5s across ~212 tickers a day. Both sides of a Kalshi book
are bids: the YES ask is 1 - (best NO bid), never read directly.

WHAT TO COMPARE. Run with --both to print the ladder-priced and book-priced
numbers side by side. The gap between them is the size of the bias every earlier
result carries.

Run:
  python3 books_rebuild.py --start 2026-08-12 --end 2026-09-07
  python3 books_rebuild.py --both
"""
import argparse
import datetime as dt
import math
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot import config as C
from kalshi_btc_bot.contracts import otm_distance
from kalshi_btc_bot.fees import taker_fee
from kalshi_btc_bot.instrument import ACTIVE as _INSTRUMENT
from kalshi_btc_bot.model import DistModel

from wing_calibration import daterange, spot_at, spot_series
from boundary_no_quote_replay import tolerant_jsonl_gz

_VOL_FLOOR = _INSTRUMENT.vol_h_floor
_VOL_CAP = _INSTRUMENT.vol_h_cap
_MODEL = DistModel()
MIN_DAYS = 8
CACHE = Path("books_rows.npz")


def top_of_book(levels) -> float:
    """Best (highest) resting price on one side, in dollars. 0.0 if empty.

    Levels come back as [price_cents, "qty"] sorted ASCENDING, so the best is
    the last — but max() is used rather than [-1] because a malformed or
    re-ordered payload should degrade to a wrong-but-sane number rather than
    silently pick the WORST level, which would look like a deep discount.
    """
    best = 0.0
    for lv in levels or []:
        try:
            p = float(lv[0]) if isinstance(lv, (list, tuple)) else float(
                lv.get("price", 0))
        except (TypeError, ValueError, AttributeError):
            continue
        best = max(best, p)
    return best / 100.0


def band_from_ticker(tk: str):
    """(low, high) for a 100-wide KXBTC range band, or None.

    97% of recorded contracts are 100 wide (measured across 20 days), so the
    band is derived from the strike rather than carried in the books stream,
    which does not record it.
    """
    i = tk.rfind("-B")
    if i < 0:
        return None
    try:
        strike = float(tk[i + 2:])
    except ValueError:
        return None
    return strike - 50.0, strike + 50.0


def build_rows(start: str, end: str, settle_tol: float):
    qs = daterange("quotes", start, end)
    bks = daterange("books", start, end)
    if not bks:
        raise SystemExit(f"no books recordings in {start}..{end}")
    s_ts, s_sp = spot_series(qs)
    print(f"  {len(s_ts):,} spot samples across {len(qs)} quote days", flush=True)

    # Regime series, as-of. The books stream carries spot but not regime.
    reg_t, reg_v = [], []
    for p in qs:
        for r in tolerant_jsonl_gz(p):
            rg = r.get("rg")
            if not rg:
                continue
            try:
                reg_t.append(dt.datetime.fromisoformat(r["t"]).timestamp())
            except Exception:
                continue
            reg_v.append(rg)
    order = np.argsort(np.asarray(reg_t))
    reg_t = list(np.asarray(reg_t)[order])
    reg_v = [reg_v[i] for i in order]
    print(f"  {len(reg_t):,} regime observations", flush=True)

    import bisect
    cols = defaultdict(list)
    seen = set()

    for bp in bks:
        day = Path(bp).stem.split("_")[1][:10]
        rows = tolerant_jsonl_gz(bp)
        before = len(cols["y"])
        for r in rows:
            tk = r.get("tk") or ""
            band = band_from_ticker(tk)
            if band is None:
                continue
            lo, hi = band
            yes_bid = top_of_book(r.get("yes"))
            no_bid = top_of_book(r.get("no"))
            if not (0.0 < yes_bid < 1.0) or not (0.0 < no_bid < 1.0):
                continue
            yes_ask = 1.0 - no_bid
            if yes_ask <= yes_bid:
                continue                       # crossed or locked; not a price
            hours = float(r.get("h") or 0.0)
            mins = hours * 60.0
            if not (0.0 < mins < 70.0):
                continue
            key = (tk, int(mins) // 2)
            if key in seen:
                continue
            spot = r.get("spot")
            if not spot:
                continue
            spot = float(spot)
            try:
                now_e = dt.datetime.fromisoformat(r["t"]).timestamp()
            except Exception:
                continue
            i = bisect.bisect_right(reg_t, now_e) - 1
            if i < 0 or now_e - reg_t[i] > 10.0:
                continue                       # no fresh regime; skip
            rg = reg_v[i]
            vol = float(rg.get("v") or 0.0)
            if vol <= 0:
                continue
            # Settlement at the expiry implied by hours-to-close.
            ss = spot_at(s_ts, s_sp, now_e + hours * 3600.0, settle_tol)
            if ss is None:
                continue
            seen.add(key)

            regime = {"regime": rg.get("r") or "?",
                      "zscore": float(rg.get("z") or 0.0),
                      "mom": float(rg.get("m") or 0.0),
                      "vol_regime": "NORMAL",
                      "direction": rg.get("d") or "",
                      "vol_compression": bool(rg.get("vc"))}
            contract = {"type": "RANGE", "low": lo, "high": hi,
                        "strike": 0.5 * (lo + hi)}
            tp = _MODEL.true_prob(contract, spot, vol, hours, regime)

            cols["y"].append(1.0 if lo <= ss < hi else 0.0)
            cols["yes_bid"].append(yes_bid)
            cols["yes_ask"].append(yes_ask)
            cols["ladder_bid"].append(float(r.get("b") or 0.0))
            cols["ladder_ask"].append(float(r.get("a") or 0.0))
            cols["true_prob"].append(tp)
            cols["hours"].append(hours)
            cols["z"].append(regime["zscore"])
            cols["otm"].append(otm_distance(contract, spot))
            cols["regime"].append(regime["regime"])
            cols["day"].append(day)
            cols["expiry"].append(tk.rsplit("-", 1)[0])
        print(f"    {day}  {len(rows):,} book rows -> {len(cols['y']) - before:,}",
              flush=True)
        del rows

    return {k: (np.asarray(v) if k in ("regime", "day", "expiry")
                else np.asarray(v, float)) for k, v in cols.items()}


def clustered(pnl, days, iters=3000, seed=53):
    by = defaultdict(list)
    for v, g in zip(pnl, days):
        by[g].append(v)
    ks = list(by)
    if len(ks) < MIN_DAYS:
        return None
    rng = np.random.default_rng(seed)
    m = np.empty(iters)
    for i in range(iters):
        p = rng.integers(0, len(ks), len(ks))
        m[i] = float(np.mean([x for j in p for x in by[ks[j]]]))
    m.sort()
    return float(m[int(0.025 * iters)]), float(m[int(0.975 * iters)])


def report(d, bid, label):
    """Score the live BOUNDARY_NO gates using `bid` as the transactable price."""
    tp, hrs, otm, zz = d["true_prob"], d["hours"], d["otm"], np.abs(d["z"])
    reg, y = d["regime"], d["y"]
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = np.where(tp > 1e-9, bid / np.maximum(tp, 1e-9), 0.0)
    ne = (1.0 - tp) - (1.0 - bid)
    struct = ((reg == "RANGING") | (reg == "REVERTING")) \
        & (zz >= 1.40) & (hrs >= 0.08) & (hrs <= 0.30) \
        & (d["yes_ask"] >= 0.10) & (d["yes_ask"] <= 0.30) \
        & (otm >= -250.0) & (otm <= -10.0)
    gated = struct & (ratio >= 1.25) & (ne >= 0.04)
    cost = 1.0 - bid
    fees = np.array([taker_fee(1, c) for c in cost], float)
    pnl = (1.0 - y) - cost - fees
    out = []
    for nm, m in (("gated (live rules)", gated),
                  ("ungated (structural only)", struct)):
        n = int(m.sum())
        if n < 20:
            out.append((nm, n, 0, float("nan"), None))
            continue
        ci = clustered(pnl[m], d["day"][m])
        out.append((nm, n, len(set(d["expiry"][m].tolist())),
                    float(pnl[m].mean()), ci))
    print(f"\n  {label}")
    print(f"  {'population':<28}{'n':>6}{'exp':>5}{'net/$1':>9}   95% CI")
    for nm, n, e, mu, ci in out:
        if n < 20:
            print(f"  {nm:<28}{n:>6}   too few")
            continue
        s = (f"[{ci[0]:+.4f}, {ci[1]:+.4f}] " +
             ("POSITIVE" if ci[0] > 0 else "NEGATIVE" if ci[1] < 0
              else "spans zero")) if ci else "(few days)"
        print(f"  {nm:<28}{n:>6}{e:>5}{mu:>+9.4f}   {s}")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", default="2026-08-12")
    ap.add_argument("--end", default="2026-09-07")
    ap.add_argument("--settle-tolerance", type=float, default=120.0)
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--both", action="store_true",
                    help="also score with the ladder bid, to size the bias")
    args = ap.parse_args()

    if CACHE.exists() and not args.rebuild:
        print(f"  loading cached rows from {CACHE}")
        z = np.load(CACHE, allow_pickle=False)
        d = {k: z[k] for k in z.files}
    else:
        d = build_rows(args.start, args.end, args.settle_tolerance)
        np.savez_compressed(CACHE, **d)
        print(f"  cached {len(d['y']):,} rows to {CACHE}")

    print(f"\n  rows {len(d['y']):,}   days {len(set(d['day'].tolist()))}   "
          f"expiries {len(set(d['expiry'].tolist()))}")
    lag = d["ladder_bid"] - d["yes_bid"]
    ok = d["ladder_bid"] > 0
    print(f"  ladder bid minus BOOK bid: mean {lag[ok].mean():+.4f}  "
          f"median {np.median(lag[ok]):+.4f}  "
          f"share stale-HIGH {100 * (lag[ok] > 0.005).mean():.0f}%")

    report(d, d["yes_bid"], "PRICED OFF THE RESTING BOOK (what you could trade)")
    if args.both:
        report(d, d["ladder_bid"],
               "PRICED OFF THE LADDER FEED (what every earlier study used)")
        print("\n  The gap between the two blocks is the bias every prior "
              "settlement\n  result carries. Book prices are the honest ones.")


if __name__ == "__main__":
    main()
