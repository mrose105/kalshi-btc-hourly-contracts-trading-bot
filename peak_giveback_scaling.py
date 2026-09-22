"""Should the peak-giveback tier be scaled to AVAILABLE PREMIUM, not to entry?

PEAK_GIVEBACK_MIN_PEAK = 0.25 requires a position to be up 25% OF ENTRY before
the giveback protection arms. That bar was set for the YES side, where a $0.20
contract can run to $1.00 and 25% is an early, ordinary move.

A NO position cannot do that. Bought at $0.85, the maximum possible gain is
$0.15 — 17.6% of entry — so 25% is UNREACHABLE and the tier never arms, no
matter how much of the available premium the position has already captured.

Measured 2026-09-21 over 113 losing round trips since 08-12: 44 of them reached
a median peak of +9.0% of entry and then exited at a median -37.8%. On a $0.85
entry, +9% is more than HALF the total premium available — a substantial real
profit, with no tier watching it.

THE ALTERNATIVE. Arm on the fraction of AVAILABLE premium captured:

    captured = (mark - entry) / (1 - entry)        NO side, max gain is 1 - entry
    captured = (mark - entry) / entry              YES side is unchanged

then exit when the gain fades to RETAIN of its peak, as the existing tier does.

METHOD. Replays the real mark path from the `marks` stream for each round trip
and fires the rule against it. The simulated exit is capped at the ACTUAL exit
time — we cannot see prices after the position closed, so the rule can only
improve or match an outcome by firing EARLIER. Nothing here can invent a better
late exit, which keeps the comparison honest.

FEES BOTH SIDES. An earlier exit still pays a taker fee, and at these prices the
fee moves with the exit price, so it is recomputed rather than carried over.

Run:  python3 peak_giveback_scaling.py
"""
import csv
import datetime as dt
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot import config as C
from kalshi_btc_bot.fees import taker_fee
from boundary_no_quote_replay import tolerant_jsonl_gz

ARM_FRACS = (0.30, 0.40, 0.50, 0.60)      # of AVAILABLE premium
RETAIN = (0.50, 0.75)                     # keep this much of the peak gain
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
    print(f"  {len(trips)} round trips since {SINCE:%Y-%m-%d}\n", flush=True)

    cache = {}
    recs = []
    for b, s in trips:
        day = (b["ts"] + dt.timedelta(hours=4)).strftime("%Y-%m-%d")
        if day not in cache:
            p = f"recordings/marks_{day}.jsonl.gz"
            cache[day] = tolerant_jsonl_gz(p) if Path(p).exists() else []
        mk = [r for r in cache[day]
              if r.get("tk") == s["ticker"] and r.get("entry")]
        if len(mk) < 5:
            continue
        is_no = s["side"] == "no"
        entry = float(b["price"])
        n = int(s["count"])
        # available premium: a NO can only run to $1.00
        avail = (1.0 - entry) if is_no else entry
        if avail <= 0:
            continue
        path = []
        for r in mk:
            a, bd = r.get("a"), r.get("b")
            if a is None or bd is None:
                continue
            mark = (1.0 - float(a)) if is_no else float(bd)
            try:
                t = dt.datetime.fromisoformat(r["t"])
            except Exception:
                continue
            path.append((t, mark))
        if len(path) < 5:
            continue
        path.sort()

        actual_px = float(s["price"])
        actual = (actual_px - entry) * n - taker_fee(n, entry) - taker_fee(n, actual_px)

        rec = {"ts": b["ts"], "side": s["side"], "n": n, "entry": entry,
               "actual": actual, "actual_px": actual_px,
               "reason": (s["reason"] or "?").split()[0]}
        for arm in ARM_FRACS:
            for keep in RETAIN:
                peak = entry
                armed = False
                fired = None
                for t, mark in path:
                    if mark > peak:
                        peak = mark
                    if not armed and (peak - entry) / avail >= arm:
                        armed = True
                    if armed:
                        floor = entry + keep * (peak - entry)
                        if mark <= floor:
                            fired = mark
                            break
                if fired is None:
                    rec[f"s{arm}_{keep}"] = actual        # rule never fired
                else:
                    rec[f"s{arm}_{keep}"] = ((fired - entry) * n
                                             - taker_fee(n, entry)
                                             - taker_fee(n, fired))
        recs.append(rec)

    if not recs:
        raise SystemExit("  no trips with usable mark paths")

    no = [r for r in recs if r["side"] == "no"]
    print(f"  {len(recs)} with mark paths  ({len(no)} NO, {len(recs)-len(no)} YES)\n")
    base = sum(r["actual"] for r in recs)
    base_no = sum(r["actual"] for r in no)
    print(f"  ACTUAL            all {base:+8.2f}     NO only {base_no:+8.2f}\n")
    print(f"  {'arm @ % premium':<18}{'retain':>8}{'all':>10}{'delta':>9}"
          f"{'NO only':>10}{'delta':>9}{'fired':>7}")
    for arm in ARM_FRACS:
        for keep in RETAIN:
            k = f"s{arm}_{keep}"
            tot = sum(r[k] for r in recs)
            tno = sum(r[k] for r in no)
            fired = sum(1 for r in recs if abs(r[k] - r["actual"]) > 1e-9)
            print(f"  {100*arm:>13.0f}%    {100*keep:>6.0f}%{tot:>10.2f}"
                  f"{tot-base:>+9.2f}{tno:>10.2f}{tno-base_no:>+9.2f}{fired:>7}")

    # what the CURRENT rule does, for reference
    cur = C.PEAK_GIVEBACK_MIN_PEAK
    print(f"\n  current PEAK_GIVEBACK_MIN_PEAK = {cur:.2f} of ENTRY.")
    reach = [r for r in no if (1.0 - r["entry"]) / r["entry"] >= cur]
    print(f"  NO trips whose MAXIMUM possible gain even reaches that bar: "
          f"{len(reach)}/{len(no)}")
    ent = np.array([r["entry"] for r in no])
    print(f"  median NO entry {np.median(ent):.2f} -> max gain "
          f"{100*(1-np.median(ent))/np.median(ent):.1f}% of entry")


if __name__ == "__main__":
    main()
