"""Would resting NO entries as maker orders have beaten crossing?

Every BOUNDARY_NO entry today CROSSES: it walks the YES bids and pays the
taker fee. Over 08-12..10-14 the replay's gross was +$58.97 and fees took
$38.75 of it; exits already rest about half the time, entries never do. So
the entry fee is the largest cost still on the table.

THE QUESTION IS ADVERSE SELECTION, not fill rate. A resting NO bid fills when
someone sells NO down to it — i.e. when the market is moving TOWARD the band,
which is exactly when a NO loses. Free fills that land disproportionately on
losers can cost more than the fee they save. So this reports, for every entry
the baseline replay actually took:

  * would a NO bid rested k ticks above the best NO bid have filled, and when;
  * the NO win rate of the entries that FILLED vs all entries — the gap is the
    adverse selection, and it is the number that decides this;
  * hold-to-settlement P&L, maker vs taker, paired by day.

THE FILL TEST IS THE SAME CONSERVATIVE ONE try_maker_fill() USES FOR EXITS:
our bid at P cents fills only when the book's NO ask (100 - best YES bid)
comes down to P — someone came to us. A real resting order can also be hit
by a taker without top-of-book printing there, so this UNDERCOUNTS fills.
Fill size is capped at the quantity showing at that price.

WHY HOLD-TO-SETTLEMENT and not the exit ladder: the ladder's tiers are
relative to the entry price and time, so a later, cheaper fill takes a
different exit path and re-using the taker trip's exit would be wrong in a
direction nobody can sign. Settlement is path-free and is what the strategy
is ultimately paid on. The ladder-adjusted figure is printed too, labelled as
the approximation it is.

Settlement is resolved from recorded spot at close_time, the same rule the
replay uses (no_exit_replay.py), and checked against the replay's own
expired_settled exits.

Usage:
    python3 no_exit_replay.py --end 2026-10-14 --dump-days .replay_out/me_base.json
    python3 maker_entry_study.py .replay_out/me_base_trips.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from collections import defaultdict

import numpy as np

from no_exit_replay import (
    build_spot_series,
    recordings_dir,
    spot_at,
    tolerant_jsonl_gz,
)

TICKS_INSIDE = (0, 1, 2)                 # 0 = join the best NO bid
WINDOWS = (30, 60, 120, 300, None)       # seconds; None = until close
CLOSE_GUARD_SECS = 60                    # stop resting this close to expiry
MIN_CLUSTERS = 30
SEED = 20261015
DRAWS = 20000


def _ts(s: str) -> float:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def _best(levels) -> tuple[int, float]:
    """(best price in cents, qty there) from a recorded level list. Levels are
    ASCENDING, so the best bid is the max, never levels[0]."""
    best, qty = 0, 0.0
    for lv in levels or []:
        try:
            p, q = int(round(float(lv[0]))), float(lv[1])
        except (TypeError, ValueError, IndexError):
            continue
        if q > 0 and p > best:
            best, qty = p, q
    return best, qty


def _qty_at_or_above(levels, price: int) -> float:
    tot = 0.0
    for lv in levels or []:
        try:
            p, q = float(lv[0]), float(lv[1])
        except (TypeError, ValueError, IndexError):
            continue
        if q > 0 and p >= price - 1e-9:
            tot += q
    return tot


def _day_paths(stream: str, days: set[str]) -> list[str]:
    d = recordings_dir()
    return [p for day in sorted(days)
            if os.path.exists(p := os.path.join(d, f"{stream}_{day}.jsonl.gz"))]


def load_inputs(trips: list[dict]):
    tickers = {t["ticker"] for t in trips}
    days = set()
    for t in trips:
        d0 = dt.datetime.fromisoformat(t["entry_t"]).astimezone(dt.timezone.utc).date()
        days |= {str(d0), str(d0 + dt.timedelta(days=1))}

    meta: dict[str, dict] = {}
    for path in _day_paths("universe", days):
        for row in tolerant_jsonl_gz(path):
            for m in row.get("m") or []:
                tk = m.get("tk")
                if tk in tickers and tk not in meta:
                    meta[tk] = {"lo": m.get("lo"), "hi": m.get("hi"), "ct": m.get("ct")}
        if len(meta) == len(tickers):
            break

    books: dict[str, list] = defaultdict(list)      # tk -> [(ts, yes, no)]
    for path in _day_paths("books", days):
        for row in tolerant_jsonl_gz(path):
            tk = row.get("tk")
            if tk not in tickers:
                continue
            try:
                ts = _ts(row["t"])
            except Exception:
                continue
            books[tk].append((ts, row.get("yes") or [], row.get("no") or []))
    for v in books.values():
        v.sort(key=lambda x: x[0])

    s_ts, s_sp = build_spot_series(_day_paths("quotes", days))
    return meta, books, s_ts, s_sp


def settle_no_won(m: dict, s_ts, s_sp) -> bool | None:
    if not m or not m.get("ct"):
        return None
    ss = spot_at(s_ts, s_sp, _ts(m["ct"]))
    if ss is None:
        return None
    lo = float(m["lo"]) if m.get("lo") is not None else float("-inf")
    hi = float(m["hi"]) if m.get("hi") is not None else float("inf")
    return not (lo <= ss <= hi)


def simulate(trip, m, series, k, window):
    """Rest a NO bid k ticks above the best NO bid at the entry moment.
    Returns (px_dollars, filled_qty, fill_delay_secs) or None if not filled /
    not restable."""
    t0 = _ts(trip["entry_t"])
    i0 = None
    for i, (ts, _, _) in enumerate(series):
        if ts <= t0:
            i0 = i
        else:
            break
    if i0 is None:
        return None
    _, yes0, no0 = series[i0]
    yb, _ = _best(yes0)
    nb, _ = _best(no0)
    if yb <= 0:
        return None
    no_ask = 100 - yb
    px = min(nb + k, no_ask - 1) if nb > 0 else no_ask - 1
    if px <= 0:
        return None
    end = _ts(m["ct"]) - CLOSE_GUARD_SECS
    if window is not None:
        end = min(end, t0 + window)
    for ts, yes, _ in series[i0 + 1:]:
        if ts > end:
            break
        ybest, _ = _best(yes)
        if ybest > 0 and 100 - ybest <= px:
            q = min(float(trip["count"]), _qty_at_or_above(yes, 100 - px))
            if q >= 1:
                return px / 100.0, int(q), ts - t0
    return None


def boot_delta(by_day: dict, rng) -> tuple[float, float, float]:
    days = sorted(by_day)
    v = np.array([by_day[d] for d in days])
    draws = rng.choice(v, size=(DRAWS, len(v)), replace=True).sum(axis=1)
    lo, hi = np.percentile(draws, [2.5, 97.5])
    p = 2 * min((draws <= 0).mean(), (draws >= 0).mean())
    return float(lo), float(hi), float(min(p, 1.0))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("trips", help="*_trips.json from no_exit_replay.py --dump-days")
    args = ap.parse_args()

    trips = [t for t in json.load(open(args.trips)) if t.get("entry_t") and t.get("count")]
    print(f"\n  MAKER-ENTRY STUDY — {len(trips)} taker entries from {args.trips}")
    meta, books, s_ts, s_sp = load_inputs(trips)

    rows = []
    unresolved = 0
    check_ok = check_n = 0
    for t in trips:
        m = meta.get(t["ticker"])
        won = settle_no_won(m, s_ts, s_sp)
        if won is None or not books.get(t["ticker"]):
            unresolved += 1
            continue
        if t["reason"].startswith("expired_settled"):
            check_n += 1
            check_ok += (t["exit_px"] >= 0.5) == won
        rows.append((t, m, won))
    print(f"  resolved {len(rows)}, unresolved {unresolved}; settlement rule agrees "
          f"with the replay's expired_settled exits on {check_ok}/{check_n}")

    base_win = np.mean([w for _, _, w in rows])
    taker_hold = defaultdict(float)
    taker_ladder = defaultdict(float)
    for t, _, won in rows:
        taker_hold[t["day"]] += (float(won) - t["entry_px"]) * t["count"] - t["entry_fee"]
        taker_ladder[t["day"]] += t["net"]
    print(f"  all entries: NO win rate {base_win:.1%}   hold-to-settle "
          f"${sum(taker_hold.values()):+.2f}   actual ladder ${sum(taker_ladder.values()):+.2f}")
    print(f"  entry fees paid: ${sum(t['entry_fee'] for t, _, _ in rows):.2f}")

    rng = np.random.default_rng(SEED)
    print(f"\n  {'k':>2} {'window':>7} {'fill':>6} {'win|fill':>8} {'win|miss':>8} "
          f"{'improve':>7} {'maker hold':>10} {'Δ vs taker':>10} {'95% CI':>18} "
          f"{'p':>5} {'ladder≈Δ':>9}")
    for k in TICKS_INSIDE:
        for w in WINDOWS:
            fills, misses = [], []
            mk_hold = defaultdict(float)
            mk_ladder = defaultdict(float)
            imp = []
            for t, m, won in rows:
                mk_hold.setdefault(t["day"], 0.0)
                mk_ladder.setdefault(t["day"], 0.0)
                r = simulate(t, m, books[t["ticker"]], k, w)
                if r is None:
                    misses.append(won)
                    continue
                px, q, _ = r
                fills.append(won)
                imp.append((t["entry_px"] - px) * 100)
                mk_hold[t["day"]] += (float(won) - px) * q
                # APPROXIMATION: same exit as the taker trip, re-priced at the
                # maker entry, scaled to the filled size, entry fee removed.
                per = (t["net"] + t["entry_fee"]) / t["count"] + (t["entry_px"] - px)
                mk_ladder[t["day"]] += per * q
            delta = {d: mk_hold[d] - taker_hold[d] for d in taker_hold}
            lo, hi, p = boot_delta(delta, rng)
            dl = sum(mk_ladder.values()) - sum(taker_ladder.values())
            n = len(rows)
            wl = "close" if w is None else f"{w}s"
            print(f"  {k:>2} {wl:>7} {len(fills)/n:>6.0%} "
                  f"{(np.mean(fills) if fills else float('nan')):>8.1%} "
                  f"{(np.mean(misses) if misses else float('nan')):>8.1%} "
                  f"{(np.mean(imp) if imp else 0):>6.1f}c "
                  f"${sum(mk_hold.values()):>+9.2f} ${sum(delta.values()):>+9.2f} "
                  f"[{lo:>+7.2f},{hi:>+7.2f}] {p:>5.2f} ${dl:>+8.2f}")
    nd = len({t["day"] for t, _, _ in rows})
    print(f"\n  {nd} day-clusters" + (f"  ⚠️ below MIN_CLUSTERS={MIN_CLUSTERS}" if nd < MIN_CLUSTERS else ""))
    print("  win|fill below the all-entry win rate = adverse selection. "
          "Δ is paired by day, two-sided; one test per row, so a row picked\n"
          "  for being best needs a max-statistic correction before it is quoted.")


if __name__ == "__main__":
    main()
