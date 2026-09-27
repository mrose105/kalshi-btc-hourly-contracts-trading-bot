"""What a rest-then-cross exit policy is actually worth, end to end.

maker_fill_rate.py measured fill RATES. This measures the POLICY, which is not
the same thing: an unfilled rest is not a zero, it is a cross at whatever the
price has become T seconds later, and that price may be worse than the one we
walked away from.

    t=0   exit decided. Rest one tick inside the standing bid instead of
          crossing. Pay no taker fee if it fills.
    t<=T  someone trades into us -> filled at the maker price, NO FEE.
    t=T   still resting -> cancel and cross at the CURRENT top of book,
          paying the taker fee as we do today.

SCOPED TO PROFIT EXITS ONLY. edge_gone, gamma_lock, time_forced_no,
misprice_captured, scalp_lock, peak_giveback. Never stops: on a stop the point
is to be out, and a resting order that does not fill leaves the position live in
exactly the case that motivated exiting. Stops keep crossing.

FILL TEST IS CONSERVATIVE. A real resting order can also be hit without the top
of book ever printing at our price, so this UNDERCOUNTS fills. It cannot
overcount, which is the right direction to be wrong in — a maker simulation that
flatters itself silently inflates every paper result that follows it.

Run:  python3 maker_exit_policy.py
"""
import csv
import datetime as dt
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot.fees import taker_fee
from boundary_no_quote_replay import normalize_universe, tolerant_jsonl_gz

TICK = 0.01
TIMEOUTS = (10, 30, 60, 120)
PROFIT_EXITS = ("edge_gone", "gamma_lock", "time_forced_no",
                "misprice_captured", "misprice_time", "scalp_lock",
                "peak_giveback", "boundary_risk")
SINCE = dt.datetime(2026, 8, 12)


def round_trips():
    rows = list(csv.DictReader(open("trades.csv")))
    for r in rows:
        r["ts"] = dt.datetime.strptime(r["timestamp"], "%Y-%m-%d %H:%M:%S")
    rows.sort(key=lambda r: r["ts"])
    ol, out = defaultdict(list), []
    for r in rows:
        k = (r["ticker"], r["side"])
        if r["action"] == "buy":
            ol[k].append(r)
        elif ol[k]:
            b = ol[k].pop(0)
            if b["ts"] >= SINCE:
                out.append((b, r))
    return out


def main() -> None:
    trips = round_trips()
    profit = [(b, s) for b, s in trips
              if (s["reason"] or "").split()[0] in PROFIT_EXITS]
    print(f"  {len(trips)} round trips since {SINCE:%Y-%m-%d}, "
          f"{len(profit)} on a profit exit\n", flush=True)

    cache = {}
    recs = []
    for b, s in profit:
        day = (s["ts"] + dt.timedelta(hours=4)).strftime("%Y-%m-%d")
        if day not in cache:
            p = f"recordings/universe_{day}.jsonl.gz"
            cache[day] = tolerant_jsonl_gz(p) if Path(p).exists() else []
        tk = s["ticker"]
        t1 = (s["ts"] + dt.timedelta(hours=4)).replace(tzinfo=dt.timezone.utc)
        path = []
        for rr in cache[day]:
            try:
                now = dt.datetime.fromisoformat(rr["t"])
            except Exception:
                continue
            if now < t1 - dt.timedelta(seconds=4):
                continue
            if now > t1 + dt.timedelta(seconds=max(TIMEOUTS) + 60):
                break
            for c in normalize_universe(rr, now):
                if c["ticker"] == tk:
                    path.append((now, float(c["bid"] or 0.0),
                                 float(c["ask"] or 0.0)))
        if len(path) < 3:
            continue
        at = [x for x in path if x[0] <= t1]
        if not at:
            continue
        _, bid0, ask0 = at[-1]
        if not (0 < bid0 < ask0 < 1):
            continue
        n = int(s["count"])
        is_no = s["side"] == "no"
        # Exiting NO sells NO, which is a YES BID; a LOWER yes bid is a HIGHER
        # NO sale price, so the greedy rest sits near the standing bid and fills
        # when the ASK falls to it. Exiting YES is the mirror.
        if is_no:
            rest = bid0 + TICK
            if rest >= ask0:
                continue
            maker_px = 1.0 - rest
            def filled(bd, a, p=rest):
                return a <= p + 1e-9
            def cross_px(bd, a):
                return 1.0 - a
        else:
            rest = ask0 - TICK
            if rest <= bid0:
                continue
            maker_px = rest
            def filled(bd, a, p=rest):
                return bd >= p - 1e-9
            def cross_px(bd, a):
                return bd

        entry = float(b["price"])
        actual_px = float(s["price"])
        actual = ((actual_px - entry) * n
                  - taker_fee(n, entry) - taker_fee(n, actual_px))

        rec = {"ts": b["ts"], "side": s["side"], "n": n, "entry": entry,
               "actual": actual, "actual_px": actual_px,
               "spread": ask0 - bid0,
               "reason": (s["reason"] or "?").split()[0]}
        for to in TIMEOUTS:
            end = t1 + dt.timedelta(seconds=to)
            hit = None
            last = (bid0, ask0)
            for (t, bd, a) in path:
                if t <= t1:
                    continue
                if t > end:
                    break
                last = (bd, a)
                if filled(bd, a):
                    hit = t
                    break
            if hit is not None:
                # Maker fill: our price, NO taker fee on the exit.
                val = (maker_px - entry) * n - taker_fee(n, entry)
                rec[f"f{to}"] = True
            else:
                # Timed out: cross at the price as it is NOW, fee as usual.
                px = cross_px(*last)
                if not (0.0 < px < 1.0):
                    px = actual_px
                val = (px - entry) * n - taker_fee(n, entry) - taker_fee(n, px)
                rec[f"f{to}"] = False
            rec[f"v{to}"] = val
        recs.append(rec)

    if not recs:
        raise SystemExit("  no exits with a spread wide enough to improve on")

    base = sum(r["actual"] for r in recs)
    print(f"  {len(recs)} profit exits with a workable spread "
          f"(mean {np.mean([r['spread'] for r in recs]):.3f})\n")
    print(f"  {'policy':<26}{'net':>10}{'delta':>9}{'filled':>9}{'per exit':>11}")
    print(f"  {'cross now (today)':<26}{base:>+10.2f}{'':>9}{'':>9}"
          f"{base/len(recs):>+11.3f}")
    for to in TIMEOUTS:
        tot = sum(r[f"v{to}"] for r in recs)
        fill = sum(1 for r in recs if r[f"f{to}"])
        print(f"  {'rest '+str(to)+'s, then cross':<26}{tot:>+10.2f}"
              f"{tot-base:>+9.2f}{100*fill/len(recs):>8.0f}%"
              f"{tot/len(recs):>+11.3f}")

    print(f"\n  by exit reason, at the best timeout:")
    best = max(TIMEOUTS, key=lambda t: sum(r[f"v{t}"] for r in recs))
    agg = defaultdict(lambda: [0, 0.0, 0.0, 0])
    for r in recs:
        a = agg[r["reason"]]
        a[0] += 1
        a[1] += r["actual"]
        a[2] += r[f"v{best}"]
        a[3] += 1 if r[f"f{best}"] else 0
    print(f"  {'reason':<20}{'n':>4}{'today':>10}{'rest '+str(best)+'s':>11}"
          f"{'delta':>9}{'filled':>8}")
    for k, (n, ac, mk, fl) in sorted(agg.items(), key=lambda x: -(x[1][2]-x[1][1])):
        print(f"  {k:<20}{n:>4}{ac:>+10.2f}{mk:>+11.2f}{mk-ac:>+9.2f}"
              f"{100*fl/n:>7.0f}%")


if __name__ == "__main__":
    main()
