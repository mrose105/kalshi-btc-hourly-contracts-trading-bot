"""If we rested our exits instead of crossing, how often would they fill?

Every order the bot places is immediate_or_cancel, so it is a taker on every
entry and every exit and pays ceil(0.07*N*P*(1-P)) each time. Exit-side fees
were 42% of all fees in the 2026-09-08 session ($1.30 of $3.07 on a +$3.13
net result). Resting instead would save that fee AND capture most of the
spread — but only on the exits that actually fill.

THE QUESTION THIS ANSWERS. At each real exit moment, if we had posted a
resting order one tick better than the standing bid instead of crossing, would
the market have come to us inside the timeout?

MECHANICS. Exiting a NO position is selling NO, which on Kalshi is a YES BID
(both sides of the book are bids; "selling" YES is a resting NO buy). Resting
at yes_bid + 1 tick sits inside the spread, ahead of the queue, without
crossing. It fills when someone sells YES down into it — observable as the
ASK falling to our price or below.

    taker now:   receive 1 - yes_ask           (cross to the NO bid)
    maker at P:  receive 1 - P, P = yes_bid+.01
    gain:        (yes_ask - yes_bid - 0.01) + the saved taker fee

Exiting a YES position (the wing) is the mirror: rest a YES ask at
yes_ask - 1 tick and wait for a buyer to lift it, observable as the BID rising
to our price.

WHY THE FILL TEST IS CONSERVATIVE. A real resting order can also be hit by
someone crossing the spread without the top-of-book ever printing at our price,
so this UNDERCOUNTS fills. It cannot overcount, which is the right direction to
be wrong in: a maker simulation that is optimistic silently inflates every
paper result that follows.

ADVERSE SELECTION IS MEASURED, NOT ASSUMED. For every filled case the script
also reports where the price went AFTER the fill. A maker fills when the market
comes to it, which is disproportionately when it is moving against you, so a
high fill rate with bad post-fill drift is worse than a low one.

Run:
  python3 maker_fill_rate.py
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

TIMEOUTS = (10, 30, 60, 120)
TICK = 0.01
# how far from the greedy (passive) price toward crossing, 0.0 = greediest
FRACS = (0.0, 0.34, 0.67)


def round_trips(since: dt.datetime):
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
            if r["ts"] >= since:
                out.append((b, r))
    return out


def main() -> None:
    since = dt.datetime(2026, 8, 12)
    trips = round_trips(since)
    print(f"  {len(trips)} exits since {since:%Y-%m-%d}\n", flush=True)

    cache = {}
    recs = []
    for b, s in trips:
        day = (s["ts"] + dt.timedelta(hours=4)).strftime("%Y-%m-%d")
        if day not in cache:
            p = f"recordings/universe_{day}.jsonl.gz"
            cache[day] = tolerant_jsonl_gz(p) if Path(p).exists() else []
        u = cache[day]
        if not u:
            continue
        tk = s["ticker"]
        t1 = (s["ts"] + dt.timedelta(hours=4)).replace(tzinfo=dt.timezone.utc)
        path = []
        for rr in u:
            try:
                now = dt.datetime.fromisoformat(rr["t"])
            except Exception:
                continue
            if now < t1 - dt.timedelta(seconds=4):
                continue
            if now > t1 + dt.timedelta(seconds=max(TIMEOUTS) + 180):
                break
            for c in normalize_universe(rr, now):
                if c["ticker"] == tk:
                    path.append((now, float(c["bid"] or 0), float(c["ask"] or 0)))
        if len(path) < 3:
            continue

        at = [x for x in path if x[0] <= t1]
        if not at:
            continue
        _, bid0, ask0 = at[-1]
        if not (0 < bid0 < ask0 < 1):
            continue
        spread = ask0 - bid0
        n = int(s["count"])
        is_no = s["side"] == "no"

        # WHERE IN THE SPREAD TO REST is the real free parameter, and spreads
        # here are usually well over one tick. `frac` is how far from the
        # PASSIVE edge toward the crossing edge we sit: 0.0 is the most
        # aggressive price (best fill price, worst fill odds), 1.0 is crossing
        # and therefore just the taker.
        #
        # Exiting NO means selling NO, which is a YES BID. A LOWER yes bid
        # means a HIGHER NO sale price, so the greedy placement is near the
        # standing bid and it fills when the ASK falls to us.
        rec = {"tk": tk, "side": s["side"], "n": n, "spread": spread}
        for frac in FRACS:
            if is_no:
                rest_yes = bid0 + TICK + frac * (ask0 - bid0 - TICK)
                if not (bid0 < rest_yes < ask0):
                    continue
                taker_px = 1.0 - ask0
                maker_px = 1.0 - rest_yes
                fill = lambda a, bd, p=rest_yes: a <= p + 1e-9
            else:
                rest_yes = ask0 - TICK - frac * (ask0 - bid0 - TICK)
                if not (bid0 < rest_yes < ask0):
                    continue
                taker_px = bid0
                maker_px = rest_yes
                fill = lambda a, bd, p=rest_yes: bd >= p - 1e-9
            rec[f"gain_{frac}"] = maker_px - taker_px
            rec[f"fee_{frac}"] = taker_fee(n, taker_px) / n
            for to in TIMEOUTS:
                end = t1 + dt.timedelta(seconds=to)
                hit = None
                for (t, bd, a) in path:
                    if t <= t1:
                        continue
                    if t > end:
                        break
                    if fill(a, bd):
                        hit = (t - t1).total_seconds()
                        break
                rec[f"f{frac}_{to}"] = hit
        if f"gain_{FRACS[0]}" not in rec:
            continue
        rec["gain_px"] = rec[f"gain_{FRACS[0]}"]
        rec["fee_saved"] = rec[f"fee_{FRACS[0]}"]
        rec["maker_px"] = 1.0 - (bid0 + TICK) if is_no else ask0 - TICK
        for to in TIMEOUTS:
            rec[f"f{to}"] = rec.get(f"f{FRACS[0]}_{to}")
        # post-fill drift: where the mark sat 60s after the earliest fill
        rec["drift"] = None
        first = next((rec[f"f{to}"] for to in TIMEOUTS if rec[f"f{to}"] is not None), None)
        if first is not None:
            tf = t1 + dt.timedelta(seconds=first + 60)
            later = [x for x in path if x[0] <= tf]
            if later:
                _, bl, al = later[-1]
                mark = (1.0 - al) if is_no else bl
                rec["drift"] = mark - maker_px
        recs.append(rec)

    if not recs:
        raise SystemExit("  no exits with usable book data")

    print(f"  {len(recs)} exits with a spread wide enough to improve on\n")
    print(f"  {'timeout':<10}{'filled':>8}{'fill rate':>11}{'median secs':>13}")
    for to in TIMEOUTS:
        hits = [r[f"f{to}"] for r in recs if r[f"f{to}"] is not None]
        print(f"  {str(to)+'s':<10}{len(hits):>8}{100*len(hits)/len(recs):>10.0f}%"
              f"{(np.median(hits) if hits else float('nan')):>13.1f}")

    print(f"\n  {'leg':<6}{'n':>5}{'mean spread':>13}{'gain/contract':>15}"
          f"{'fee saved':>11}{'total/contract':>16}")
    for side in ("no", "yes"):
        g = [r for r in recs if r["side"] == side]
        if not g:
            continue
        gp = np.mean([r["gain_px"] for r in g])
        fs = np.mean([r["fee_saved"] for r in g])
        print(f"  {side:<6}{len(g):>5}{np.mean([r['spread'] for r in g]):>13.3f}"
              f"{gp:>+15.4f}{fs:>+11.4f}{gp+fs:>+16.4f}")

    print(f"\n  PLACEMENT SWEEP — where in the spread to rest")
    print(f"  frac 0.00 = greediest price (best fill px, worst odds); "
          f"1.00 would be crossing\n")
    print(f"  {'frac':<7}{'gain/ct':>9}" +
          "".join(f"{str(t)+'s fill':>11}" for t in TIMEOUTS) +
          "".join(f"{str(t)+'s $':>10}" for t in TIMEOUTS))
    for frac in FRACS:
        have = [r for r in recs if f"gain_{frac}" in r]
        if not have:
            continue
        g = np.mean([r[f"gain_{frac}"] for r in have])
        line = f"  {frac:<7.2f}{g:>+9.4f}"
        rates, dollars = [], []
        for to in TIMEOUTS:
            hits = [r for r in have if r.get(f"f{frac}_{to}") is not None]
            rates.append(f"{100*len(hits)/len(have):>10.0f}%")
            dollars.append(sum((r[f"gain_{frac}"] + r[f"fee_{frac}"]) * r["n"]
                               for r in hits))
        line += "".join(rates) + "".join(f"{d:>+10.2f}" for d in dollars)
        print(line)
    print(f"\n  dollars are the TOTAL across all {len(recs)} exits in the sample,")
    print(f"  counting only the ones that filled (unfilled = cross later, so 0).")

    dr = [r["drift"] for r in recs if r.get("drift") is not None]
    if dr:
        d = np.array(dr)
        print(f"\n  ADVERSE SELECTION — mark 60s after fill, vs our fill price:")
        print(f"    n={len(d)}  mean {d.mean():+.4f}  median {np.median(d):+.4f}"
              f"  worse-after {100*(d<0).mean():.0f}%")
        print(f"    (negative = the price kept moving against us after we filled,")
        print(f"     i.e. we were the one giving liquidity to an informed taker)")


if __name__ == "__main__":
    main()
