"""What happened AFTER each exit — did we sell too early, or not early enough?

Every exit in trades.csv is followed forward through the `universe` ladder to
settlement, so each closed position is scored against what holding it would
actually have paid. This is not a simulation: the entries, exits, prices and
sizes are the live bot's own fills, and the continuation is the recorded book.

THREE QUESTIONS, one measurement:

  gamma_lock / profit exits   Is the lock too tight? If the contract kept
                              running after we sold, the follow-through is money
                              left on the table and the answer is yes.
  misprice_failed stops       Is the stop firing on noise? A stopped position
                              that recovers by settlement was whipsawed; one
                              that keeps falling was saved.
  every other reason          Reported alongside so the two above are read
                              against the rest rather than in isolation.

WHY THIS BEATS A THRESHOLD SWEEP. Sweeping the stop or the lock over a backtest
re-prices entries too, so a change to an exit silently changes which trades were
taken and the comparison stops being like-for-like. Here the position is fixed —
same contract, same entry, same size — and only the exit moves.

MARK vs FILL. Continuation prices come from the same top-of-book the bot sees.
An exit sells NO at (1 - yes_ask) and sells YES at the yes bid, and re-entry is
not modelled: this measures the value of NOT having sold, which is the question,
rather than the value of a round trip.

FEES. The actual exit paid a taker fee; holding to settlement pays none, because
Kalshi settles free. That asymmetry is real and is why "hold longer" can win on
a position whose price never moved, so it is applied rather than netted out.

Run:
  python3 exit_counterfactual.py
  python3 exit_counterfactual.py --reason gamma_lock --detail
"""
import argparse
import csv
import datetime as dt
import re
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot.fees import taker_fee
from wing_calibration import spot_at, spot_series, daterange
from boundary_no_quote_replay import normalize_universe, tolerant_jsonl_gz

HORIZONS = (1, 2, 5, 10, 20)          # minutes held beyond the actual exit
MIN_DAYS = 8


def round_trips(path="trades.csv"):
    rows = list(csv.DictReader(open(path)))
    for r in rows:
        r["ts"] = dt.datetime.strptime(r["timestamp"], "%Y-%m-%d %H:%M:%S")
    rows.sort(key=lambda r: r["ts"])
    open_lots, trips = defaultdict(list), []
    for r in rows:
        k = (r["ticker"], r["side"])
        if r["action"] == "buy":
            open_lots[k].append(r)
        elif open_lots[k]:
            b = open_lots[k].pop(0)
            try:
                px_in, px_out = float(b["price"]), float(r["price"])
            except (TypeError, ValueError):
                continue
            trips.append({
                "tk": r["ticker"], "side": r["side"],
                "n": int(r["count"] or 0),
                "in_t": b["ts"], "out_t": r["ts"],
                "in_px": px_in, "out_px": px_out,
                "pnl": float(r["pnl"] or 0.0),
                "reason": (r["reason"] or "").split()[0] or "?",
                "mode": r["mode"],
            })
    return trips


def utc_day(ts: dt.datetime) -> str:
    """Recordings are UTC-dated; trades.csv timestamps are local (EDT = UTC-4).

    Getting this wrong silently looks up the wrong file and reports "no
    continuation" for every late-afternoon trade, which reads as missing data
    rather than as a timezone bug.
    """
    return (ts + dt.timedelta(hours=4)).strftime("%Y-%m-%d")


def load_day(day: str, cache: dict):
    if day in cache:
        return cache[day]
    up = f"recordings/universe_{day}.jsonl.gz"
    if not Path(up).exists():
        cache[day] = None
        return None
    rows = tolerant_jsonl_gz(up)
    by_tk = defaultdict(list)
    for row in rows:
        try:
            now = dt.datetime.fromisoformat(row["t"])
        except Exception:
            continue
        for c in normalize_universe(row, now):
            by_tk[c["ticker"]].append((now, float(c["bid"] or 0.0),
                                       float(c["ask"] or 0.0),
                                       str(c.get("close_time") or "")))
    for v in by_tk.values():
        v.sort(key=lambda x: x[0])
    cache[day] = by_tk
    return by_tk


def value_at(series, when, side):
    """Top-of-book value of the position at `when`, as-of (never look-ahead)."""
    lo, hi = 0, len(series)
    while lo < hi:
        mid = (lo + hi) // 2
        if series[mid][0] <= when:
            lo = mid + 1
        else:
            hi = mid
    if lo == 0:
        return None
    _, bid, ask, _ = series[lo - 1]
    if side == "yes":
        return bid if bid > 0 else None
    v = 1.0 - ask
    return v if 0.0 < v < 1.0 else None


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--reason", help="only this exit reason")
    ap.add_argument("--detail", action="store_true", help="per-trade rows")
    ap.add_argument("--settle-tolerance", type=float, default=120.0)
    args = ap.parse_args()

    trips = round_trips()
    qs = daterange("quotes", "2026-07-01", "2026-12-31")
    s_ts, s_sp = spot_series(qs)
    print(f"  {len(trips)} round trips, {len(s_ts):,} spot samples\n", flush=True)

    cache = {}
    out = defaultdict(list)
    detail = []
    for t in trips:
        if args.reason and not t["reason"].startswith(args.reason):
            continue
        day = utc_day(t["out_t"])
        by_tk = load_day(day, cache)
        if not by_tk or t["tk"] not in by_tk:
            continue
        series = by_tk[t["tk"]]
        # Recording timestamps carry +00:00; trades.csv timestamps are naive
        # local. Attach UTC after shifting, or every comparison below raises.
        out_utc = (t["out_t"] + dt.timedelta(hours=4)).replace(
            tzinfo=dt.timezone.utc)

        # Value actually realized, per contract, net of the exit fee paid.
        realized = t["out_px"] - t["in_px"] - taker_fee(1, t["out_px"])

        row = {"tk": t["tk"], "side": t["side"], "reason": t["reason"],
               "n": t["n"], "in_px": t["in_px"], "out_px": t["out_px"],
               "realized": realized, "day": day}

        for h in HORIZONS:
            v = value_at(series, out_utc + dt.timedelta(minutes=h), t["side"])
            row[f"h{h}"] = None if v is None else v - t["in_px"] - taker_fee(1, v)

        # Settlement: free, so no exit fee.
        close_raw = series[-1][3]
        settled = None
        try:
            close = dt.datetime.fromisoformat(
                close_raw.replace("Z", "+00:00")).timestamp()
            ss = spot_at(s_ts, s_sp, close, args.settle_tolerance)
            if ss is not None:
                m = re.search(r"-B(\d+)", t["tk"])
                if m:
                    band = float(m.group(1))
                    lo_b, hi_b = band - 50.0, band + 50.0
                    won = 1.0 if lo_b <= ss < hi_b else 0.0
                    payoff = won if t["side"] == "yes" else 1.0 - won
                    settled = payoff - t["in_px"]
        except Exception:
            pass
        row["settle"] = settled
        out[t["reason"]].append(row)
        detail.append(row)

    if not detail:
        raise SystemExit("  no trades matched (check recordings coverage)")

    def agg(rows, key):
        v = [r[key] for r in rows if r.get(key) is not None]
        return (float(np.mean(v)), len(v)) if v else (None, 0)

    print(f"  Per-contract P&L. `actual` is what the bot realized; the rest is "
          f"what\n  holding that same position longer would have paid. "
          f"Settlement pays no fee.\n")
    hdr = (f"  {'exit reason':<20}{'n':>5}{'actual':>9}" +
           "".join(f"{'+' + str(h) + 'm':>9}" for h in HORIZONS) +
           f"{'settle':>9}")
    print(hdr)
    print("  " + "-" * (len(hdr) - 2))
    for reason in sorted(out, key=lambda k: -len(out[k])):
        rows = out[reason]
        if len(rows) < 3:
            continue
        a, _ = agg(rows, "realized")
        line = f"  {reason:<20}{len(rows):>5}{a:>+9.4f}"
        for h in HORIZONS:
            m, k = agg(rows, f"h{h}")
            line += ("       --" if m is None else f"{m:>+9.4f}")
        m, k = agg(rows, "settle")
        line += ("       --" if m is None else f"{m:>+9.4f}")
        print(line)

    # The two questions, stated as differences against what was actually done.
    print(f"\n  DIFFERENCE vs the actual exit (positive = holding was better):")
    for reason in sorted(out, key=lambda k: -len(out[k])):
        rows = out[reason]
        if len(rows) < 3:
            continue
        best_h, best_v = None, None
        for h in list(HORIZONS) + ["settle"]:
            key = "settle" if h == "settle" else f"h{h}"
            pair = [(r[key], r["realized"]) for r in rows
                    if r.get(key) is not None]
            if len(pair) < 3:
                continue
            d = float(np.mean([a - b for a, b in pair]))
            if best_v is None or d > best_v:
                best_h, best_v = h, d
        if best_v is None:
            continue
        tag = "settlement" if best_h == "settle" else f"+{best_h}m"
        verdict = ("HOLDING BETTER" if best_v > 0.005
                   else "EXIT FINE" if best_v > -0.005 else "EXIT BETTER")
        # DAY-CLUSTERED INTERVAL on the difference, and the win rate behind it.
        # A +0.20 mean can be three large recoveries carrying thirty-one
        # unchanged trades, which is a different fact and a different fix.
        key = "settle" if best_h == "settle" else f"h{best_h}"
        by_day: dict = defaultdict(list)
        for r in rows:
            if r.get(key) is not None:
                by_day[r["day"]].append(r[key] - r["realized"])
        diffs = [d for v in by_day.values() for d in v]
        better = sum(1 for d in diffs if d > 0)
        ci = ""
        if len(by_day) >= MIN_DAYS:
            days = list(by_day)
            rng = np.random.default_rng(19)
            means = np.empty(3000)
            for i in range(3000):
                pick = rng.integers(0, len(days), len(days))
                means[i] = float(np.mean([d for j in pick for d in by_day[days[j]]]))
            means.sort()
            lo_, hi_ = means[75], means[2924]
            sig = ("SIGNIFICANT" if lo_ > 0 else
                   "SIGNIFICANT(-)" if hi_ < 0 else "spans zero")
            ci = f"  95% CI [{lo_:+.4f}, {hi_:+.4f}] {sig}"
        else:
            ci = f"  ({len(by_day)}d, too few for an interval)"
        print(f"    {reason:<20} best = {tag:<11}{best_v:>+8.4f}/contract   "
              f"{verdict}")
        print(f"      {better}/{len(diffs)} trades improved{ci}")

    if args.detail:
        print(f"\n  {'ticker':<26}{'side':>5}{'in':>7}{'out':>7}"
              f"{'actual':>9}{'settle':>9}")
        for r in detail:
            s = "   --" if r["settle"] is None else f"{r['settle']:>+9.4f}"
            print(f"  {r['tk']:<26}{r['side']:>5}{r['in_px']:>7.2f}"
                  f"{r['out_px']:>7.2f}{r['realized']:>+9.4f}{s}")


if __name__ == "__main__":
    main()
