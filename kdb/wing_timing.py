"""Wing TIMING: buy the wing at the NO fire (current) or wait N minutes?

Per event-hour, at the hour's first BOUNDARY_NO fire (band_snaps is_fire):
  current          buy the spot band at the fire                     (live rule)
  follow N         wait N min, buy the band spot is in THEN          (lets a move play out)
  confirm N        wait N min, buy only if spot is still in the fire-time band, else no wing
  follow N (calm)  wait N min, buy the band spot is in then, but only if spot moved < $50
                   over the last 5 min at that moment (the move has stalled), else no wing
Prices: book ask at the moment of purchase (minute snapshot, <=10 s old), taker fee,
ask 0.03-0.45 (the wing price rule), held to official settlement. 1 contract per hour.
Paired by day vs current; day bootstrap. 9 variants are tested, so a single p near
0.05 is not evidence — the max-stat corrected p is printed too.

Run: python3 kdb/wing_timing.py
"""
from __future__ import annotations

import os
import random
from collections import defaultdict

import duckdb
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PQ = os.path.join(ROOT, "recordings", "parquet")
SEED, ITER = 7, 5000

SNAPS = f"""
SELECT s.*, CASE WHEN st.expiration_value >= s.lo AND st.expiration_value <= s.hi THEN 1.0 ELSE 0.0 END AS won
FROM read_parquet('{PQ}/band_snaps/*/*.parquet', hive_partitioning=true) s
JOIN read_parquet('{PQ}/settlements.parquet') st ON st.event = s.event
"""


def main():
    con = duckdb.connect(); con.sql("SET TimeZone='UTC'")
    con.sql(f"CREATE TABLE s AS {SNAPS}")
    # first fire per event; the spot band row at that snapshot (may be absent/out of price range)
    con.sql("""CREATE TABLE f AS
      SELECT event, day, min(ts) AS ts_f FROM s WHERE is_fire GROUP BY event, day""")
    con.sql("""CREATE TABLE f0 AS
      SELECT f.*, s.ticker AS f_ticker, s.book_ask AS f_ask, s.won AS f_won
      FROM f LEFT JOIN s ON s.event = f.event AND s.ts = f.ts_f AND s.k = 0""")
    fires = con.sql("SELECT * FROM f0").df()
    print(f"{len(fires)} fire hours, {fires['day'].nunique()} days")

    def fee(p): return np.ceil(7 * p * (1 - p) - 1e-9) / 100
    def pnl(won, ask):
        if ask is None or not np.isfinite(ask) or not (0.03 <= ask <= 0.45):
            return None
        return won - ask - fee(ask)

    pol = {"current (at fire)": {}}
    for _, r in fires.iterrows():
        pol["current (at fire)"][r["event"]] = (r["day"], pnl(r["f_won"], r["f_ask"]))
    for n in (2, 5, 10):
        later = con.sql(f"""
          SELECT f0.event, f0.day, f0.f_ticker, s.ticker, s.book_ask, s.won, s.mv300, s.k
          FROM f0 JOIN s ON s.event = f0.event AND s.is_minute AND s.k = 0
               AND s.ts >= f0.ts_f + INTERVAL {n} MINUTE AND s.mins_left >= 1
          QUALIFY row_number() OVER (PARTITION BY f0.event ORDER BY s.ts) = 1""").df()
        lm = {r["event"]: r for _, r in later.iterrows()}
        for name in (f"follow {n}m", f"confirm {n}m", f"follow {n}m (calm)"):
            pol[name] = {}
        for _, f in fires.iterrows():
            r = lm.get(f["event"])
            if r is None:
                for name in (f"follow {n}m", f"confirm {n}m", f"follow {n}m (calm)"):
                    pol[name][f["event"]] = (f["day"], None)
                continue
            p = pnl(r["won"], r["book_ask"])
            pol[f"follow {n}m"][f["event"]] = (f["day"], p)
            pol[f"confirm {n}m"][f["event"]] = (f["day"], p if r["ticker"] == f["f_ticker"] else None)
            calm = r["mv300"] is not None and np.isfinite(r["mv300"]) and abs(r["mv300"]) < 50
            pol[f"follow {n}m (calm)"][f["event"]] = (f["day"], p if calm else None)

    days = sorted(fires["day"].unique())
    daily = {k: defaultdict(float) for k in pol}
    for k, ev in pol.items():
        for d, p in ev.values():
            if p is not None:
                daily[k][d] += p
    print(f"\n{'policy':22} {'wings':>6} {'total':>8} {'per wing':>9}")
    for k, ev in pol.items():
        ps = [p for _, p in ev.values() if p is not None]
        print(f"{k:22} {len(ps):6d} {sum(ps):+8.2f} {sum(ps)/max(len(ps),1):+9.4f}")

    rng = random.Random(SEED)
    draws = [[rng.randrange(len(days)) for _ in days] for _ in range(ITER)]
    base = [daily["current (at fire)"].get(d, 0) for d in days]
    names = [k for k in pol if not k.startswith("current")]
    deltas = {k: [daily[k].get(d, 0) - b for d, b in zip(days, base)] for k in names}
    # max-stat: bootstrap of centred deltas, max over policies
    maxes = []
    for dr in draws:
        maxes.append(max(sum(deltas[k][i] - np.mean(deltas[k]) for i in dr) for k in names))
    half = days[len(days) // 2]
    print(f"\npaired vs current, $ per 1-contract wing ({len(days)} days, split {half})")
    print(f"{'policy':22} {'delta':>8} {'95% CI':>19} {'p(<=0)':>7} {'p_maxstat':>9} {'halves':>16} {'days +/-':>9}")
    for k in names:
        v = deltas[k]; obs = sum(v)
        bs = sorted(sum(v[i] for i in dr) for dr in draws)
        p = sum(b <= 0 for b in bs) / ITER
        pmax = sum(m >= obs for m in maxes) / ITER
        h1 = sum(x for d, x in zip(days, v) if d < half); h2 = sum(x for d, x in zip(days, v) if d >= half)
        print(f"{k:22} {obs:+8.2f} [{bs[int(.025*ITER)]:+7.2f},{bs[int(.975*ITER)]:+7.2f}] {p:7.3f} "
              f"{pmax:9.3f} {h1:+8.2f}{h2:+8.2f} {sum(x>1e-9 for x in v):4d}/{sum(x<-1e-9 for x in v):<4d}")


if __name__ == "__main__":
    main()
