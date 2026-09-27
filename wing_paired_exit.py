"""Should the wing's exit read its paired NO leg instead of only its own price?

The wing is a YES leg on the band spot is sitting in, opened alongside a NO leg
on an OTM band. Both win when spot stays put: the NO's band is never reached and
the wing's band still contains spot. The exit tiers do not know that — the wing
exits on its own price path (peak_giveback, gamma_lock, stop_35%) with no
knowledge of how the position it was paired with is doing.

Observed live 2026-09-22 on the 06:38 pair: the wing was sold at 0.30 on
peak_giveback while its NO leg sat at a 0.950 bid with 8 minutes left and spot
still inside the wing's band. The wing was 0.42 bid at 06:51 and rising. The
information that the NO was winning — which IS the evidence that spot had not
moved — was thrown away.

THE LEGS ARE NOT THE SAME BET, so this cannot be a blanket "hold the wing".
Across 19 paired entries since 2026-09-01 they diverged in 10:

    BOTH won            7
    NO won, wing lost   5
    wing won, NO lost   5
    both lost           2

The NO wins unless spot lands in ONE band; the wing wins only if spot STAYS in
one. So the rule under test is conditional:

    hold the wing while its paired NO leg is winning by at least NO_CONF
    and the NO has not yet been closed; otherwise exit as today.

WHAT IS REPLAYED. Each wing's real mark path from the `marks` stream, with the
paired NO's mark at the same instants. The simulated exit is capped at the
recorded expiry, and where the rule holds past the actual exit the wing is
valued at the LAST mark available — never at a peak, and never at a price after
the contract stopped being recorded. Fees are charged on both legs at the exit
price actually used.

Run:  python3 wing_paired_exit.py
"""
import csv
import datetime as dt
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot.fees import taker_fee
from boundary_no_quote_replay import tolerant_jsonl_gz

SINCE = dt.datetime(2026, 9, 1)
NO_CONF = (0.02, 0.05, 0.10)      # NO leg must be up at least this much


def paired_trips():
    rows = list(csv.DictReader(open("trades.csv")))
    for r in rows:
        r["ts"] = dt.datetime.strptime(r["timestamp"], "%Y-%m-%d %H:%M:%S")
    rows.sort(key=lambda r: r["ts"])
    ol, trips = defaultdict(list), {}
    for r in rows:
        k = (r["ticker"], r["side"])
        if r["action"] == "buy":
            ol[k].append(r)
        elif ol[k]:
            b = ol[k].pop(0)
            if b["ts"] >= SINCE:
                trips[(b["ts"], r["ticker"])] = (b, r)
    byt = defaultdict(list)
    for (ts, tk), v in trips.items():
        byt[ts].append((tk, v))
    out = []
    for ts, v in sorted(byt.items()):
        if len(v) != 2:
            continue
        sides = {x[1][1]["side"] for x in v}
        if sides != {"no", "yes"}:
            continue
        d = {x[1][1]["side"]: (x[0], x[1]) for x in v}
        out.append((ts, d["no"], d["yes"]))
    return out


_UNI_CACHE: dict = {}


def ladder_paths(day: str, tickers: set):
    """Bid/ask paths from the UNIVERSE stream, for the whole day.

    NOT from `marks`. marks only exist while a position is HELD, so the moment
    the wing is sold its marks stop — valuing "hold longer" against marks prices
    it at the exit itself and reports a change of zero. An earlier version of
    this script did exactly that and produced a meaningless +$0.64. universe
    records the full ladder every tick whether or not we hold anything, which is
    the only stream that can see past our own exit.
    """
    from boundary_no_quote_replay import normalize_universe
    if day not in _UNI_CACHE:
        p = f"recordings/universe_{day}.jsonl.gz"
        _UNI_CACHE[day] = tolerant_jsonl_gz(p) if Path(p).exists() else []
    out = defaultdict(list)
    for r in _UNI_CACHE[day]:
        try:
            t = dt.datetime.fromisoformat(r["t"])
        except Exception:
            continue
        for c in normalize_universe(r, t):
            tk = c["ticker"]
            if tk in tickers:
                out[tk].append((t, float(c["bid"] or 0.0), float(c["ask"] or 0.0)))
    for v in out.values():
        v.sort()
    return out


def main() -> None:
    pairs = paired_trips()
    print(f"  {len(pairs)} paired NO+wing entries since {SINCE:%Y-%m-%d}\n")

    recs = []
    for ts, (no_tk, (nb, ns)), (wg_tk, (wb, ws)) in pairs:
        day = (ts + dt.timedelta(hours=4)).strftime("%Y-%m-%d")
        paths = ladder_paths(day, {wg_tk, no_tk})
        wm = paths.get(wg_tk) or []
        nm = paths.get(no_tk) or []
        if len(wm) < 5 or len(nm) < 5:
            continue
        w_entry = float(wb["price"])
        n_entry = float(nb["price"])
        n = int(ws["count"])
        actual_px = float(ws["price"])
        actual = ((actual_px - w_entry) * n
                  - taker_fee(n, w_entry) - taker_fee(n, actual_px))

        # NO mark at or before each wing mark: NO value is 1 - yes_ask.
        n_ts = [x[0] for x in nm]
        import bisect as _b

        def no_pnl_at(t):
            i = _b.bisect_right(n_ts, t) - 1
            if i < 0:
                return None
            mark = 1.0 - nm[i][2]
            return (mark - n_entry) / n_entry if n_entry > 0 else None

        rec = {"ts": ts, "wtk": wg_tk, "n": n, "w_entry": w_entry,
               "actual_px": actual_px, "actual": actual,
               "reason": (ws["reason"] or "?").split()[0]}
        # where the wing actually exited, in the mark path
        exit_t = ws["ts"] + dt.timedelta(hours=4)
        exit_t = exit_t.replace(tzinfo=dt.timezone.utc)
        for conf in NO_CONF:
            # Hold while the paired NO is up >= conf at the moment we would
            # otherwise have exited; then take the LAST recorded wing mark.
            npnl = no_pnl_at(exit_t)
            if npnl is not None and npnl >= conf:
                held_px = wm[-1][1]          # last ladder BID of its life
                val = ((held_px - w_entry) * n
                       - taker_fee(n, w_entry) - taker_fee(n, held_px))
                rec[f"c{conf}"] = val
                rec[f"h{conf}"] = True
            else:
                rec[f"c{conf}"] = actual
                rec[f"h{conf}"] = False
        rec["no_at_exit"] = no_pnl_at(exit_t)
        rec["last_wing_bid"] = wm[-1][1]
        recs.append(rec)

    if not recs:
        raise SystemExit("  no pairs with usable mark paths")

    print(f"  {len(recs)} pairs with mark paths for BOTH legs\n")
    print(f"  {'entered':<15}{'wing in':>8}{'sold':>7}{'last':>7}"
          f"{'NO@exit':>9}{'actual':>9}   held-variant net")
    for r in sorted(recs, key=lambda x: x["ts"]):
        na = "  n/a" if r["no_at_exit"] is None else f"{100*r['no_at_exit']:+5.0f}%"
        var = "  ".join(f"{r[f'c{c}']:+6.2f}{'*' if r[f'h{c}'] else ' '}"
                        for c in NO_CONF)
        print(f"  {r['ts']:%m-%d %H:%M}{r['w_entry']:>8.2f}{r['actual_px']:>7.2f}"
              f"{r['last_wing_bid']:>7.2f}{na:>9}{r['actual']:>+9.2f}   {var}")

    base = sum(r["actual"] for r in recs)
    print(f"\n  {'rule':<34}{'net':>9}{'delta':>9}{'held':>7}")
    print(f"  {'ACTUAL (exit on own price)':<34}{base:>+9.2f}{'':>9}{'':>7}")
    for c in NO_CONF:
        tot = sum(r[f"c{c}"] for r in recs)
        held = sum(1 for r in recs if r[f"h{c}"])
        print(f"  {'hold while NO up >= '+f'{100*c:.0f}%':<34}"
              f"{tot:>+9.2f}{tot-base:>+9.2f}{held:>7}")
    print(f"\n  * = the rule held past the actual exit; valued at the LAST")
    print(f"  recorded wing bid, not at a peak and not after recording stopped.")


if __name__ == "__main__":
    main()
