"""Learn the situations from the data, walk-forward (no look-ahead).

Reads recordings/parquet/band_snaps (python3 kdb/band_snaps.py) + settlements.
A gradient-boosted model predicts each trade's settlement P&L from the situation
(band position, moves, z, mom, vol, time left, price, model-vs-market...). It is
trained ONLY on days before the block it scores; blocks are 7 days, the first 28
days are training-only. Every number below is out-of-sample.

Three questions:
  MAP   every band, every minute: does the situation predict (won - mid) at all?
        If the top-decile prediction doesn't realise more than the bottom decile,
        there is no situational mispricing to extract, whatever the strategy.
  WING  at the first NO fire of each hour, pick ONE YES band among spot band,
        one toward the NO band, one away. Rules vs the learned pick, paired by day.
  NO    the bands the bot sells: take all vs take only where the model expects
        a profit. NOTE held-to-settlement P&L - the bot exits earlier.

Units: $ per 1 contract, book prices, taker fee in, official settlement.
Predictions land in recordings/parquet/situations_oos.parquet for DuckDB.

Run:  python3 kdb/situations.py      (re-run as data accumulates; seed fixed)
"""
from __future__ import annotations

import os
import random
import sys
from collections import defaultdict

import duckdb
import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PQ = os.environ.get("KDB_OUT", os.path.join(ROOT, "recordings", "parquet"))
SEED, ITER, BLOCK, WARM = 7, 5000, 7, 28

FEATS = ["k", "abs_k", "k_z", "k_mom", "dist_w", "pos_in_band", "mins_left", "z", "abs_z",
         "mom", "vol_h", "lag_tw", "mv20", "mv60", "mv300", "mv900", "in_band_15m",
         "mid", "spread", "model_gap", "ranging", "width", "hour_utc"]

BASE = f"""
SELECT s.*, (s.book_bid + s.book_ask) / 2 AS mid, s.book_ask - s.book_bid AS spread,
       abs(s.k) AS abs_k, abs(s.z) AS abs_z,
       CASE WHEN s.width > 0 THEN s.dist_edge / s.width END AS dist_w,
       s.true_p - (s.book_bid + s.book_ask) / 2 AS model_gap,
       (s.regime = 'RANGING')::INT AS ranging, s.in_band_15m::INT AS in_band_15m_i,
       hour(s.ts) AS hour_utc,
       -- lag move signed toward the band, like the live lag filter
       CASE WHEN s.dspot_lag IS NULL THEN NULL
            WHEN (s.lo + s.hi) / 2 > s.spot THEN s.dspot_lag ELSE -s.dspot_lag END AS lag_tw,
       CASE WHEN st.expiration_value >= s.lo AND st.expiration_value <= s.hi THEN 1.0 ELSE 0.0 END AS won
FROM read_parquet('{PQ}/band_snaps/*/*.parquet', hive_partitioning=true) s
JOIN read_parquet('{PQ}/settlements.parquet') st ON st.event = s.event
WHERE s.book_bid > 0 AND s.book_ask < 1 AND s.book_ask > s.book_bid
"""


def fee(p: np.ndarray) -> np.ndarray:
    return np.ceil(7 * p * (1 - p) - 1e-9) / 100


def X(df) -> np.ndarray:
    d = df.copy()
    d["in_band_15m"] = d["in_band_15m_i"]
    return d[FEATS].astype(float).to_numpy()


def walk_forward(df, ycol: str, label: str, max_train: int | None = None) -> np.ndarray:
    """Out-of-sample predictions; NaN for warm-up days."""
    days = sorted(df["day"].unique())
    pred = np.full(len(df), np.nan)
    dayv = df["day"].to_numpy()
    Xa, ya = X(df), df[ycol].to_numpy()
    rng = np.random.default_rng(SEED)
    for b0 in range(WARM, len(days), BLOCK):
        test_days = set(days[b0:b0 + BLOCK])
        tr = np.isin(dayv, days[:b0]); te = np.isin(dayv, list(test_days))
        idx = np.flatnonzero(tr)
        if max_train and len(idx) > max_train:
            idx = rng.choice(idx, max_train, replace=False)
        m = HistGradientBoostingRegressor(max_depth=3, learning_rate=0.05, max_iter=200,
                                          min_samples_leaf=max(50, len(idx) // 200),
                                          l2_regularization=1.0, random_state=SEED)
        m.fit(Xa[idx], ya[idx])
        pred[te] = m.predict(Xa[te])
    n = np.isfinite(pred).sum()
    print(f"  [{label}] {len(days)} days, {n} out-of-sample rows "
          f"(first {WARM} days train-only, refit every {BLOCK} days)", flush=True)
    return pred


def boot(daily: dict, days: list) -> tuple:
    vals = [daily.get(d, 0.0) for d in days]
    rng = random.Random(SEED)
    bs = sorted(sum(vals[rng.randrange(len(days))] for _ in days) for _ in range(ITER))
    half = days[len(days) // 2]
    h1 = sum(v for d, v in zip(days, vals) if d < half)
    h2 = sum(v for d, v in zip(days, vals) if d >= half)
    return (sum(vals), bs[int(.025 * ITER)], bs[int(.975 * ITER)],
            sum(b <= 0 for b in bs) / ITER, h1, h2,
            sum(v > 1e-9 for v in vals), sum(v < -1e-9 for v in vals))


def deciles(pred, y, day, label):
    ok = np.isfinite(pred)
    p, yy, dd = pred[ok], y[ok], day[ok]
    q = np.quantile(p, np.linspace(0, 1, 11))
    b = np.clip(np.searchsorted(q, p, side="right") - 1, 0, 9)
    print(f"\n  {label}: out-of-sample, rows bucketed by PREDICTED value (0 = lowest)")
    print(f"  {'decile':>6} {'n':>8} {'pred':>8} {'realised':>9} {'t_days':>7}")
    for i in range(10):
        s = b == i
        per = defaultdict(list)
        for d, v in zip(dd[s], yy[s]):
            per[d].append(v)
        dm = np.array([np.mean(v) for v in per.values()])
        t = dm.mean() / dm.std(ddof=1) * np.sqrt(len(dm)) if len(dm) > 2 and dm.std() > 0 else np.nan
        print(f"  {i:6d} {s.sum():8d} {p[s].mean():+8.4f} {yy[s].mean():+9.4f} {t:7.2f}")
    # day-clustered top-minus-bottom spread
    per = defaultdict(lambda: [[], []])
    for bi, d, v in zip(b, dd, yy):
        if bi == 9: per[d][0].append(v)
        if bi == 0: per[d][1].append(v)
    diffs = np.array([np.mean(a) - np.mean(c) for a, c in per.values() if a and c])
    if len(diffs) > 2:
        print(f"  top - bottom decile, per day: {diffs.mean():+.4f}  "
              f"t_days {diffs.mean() / diffs.std(ddof=1) * np.sqrt(len(diffs)):+.2f}  ({len(diffs)} days)")


def show(name, r):
    obs, lo, hi, p, h1, h2, bt, wr = r
    print(f"  {name:36} {obs:+8.2f} [{lo:+7.2f},{hi:+7.2f}] p(<=0) {p:5.3f}  "
          f"halves {h1:+7.2f} {h2:+7.2f}  days +{bt}/-{wr}")


def main() -> None:
    con = duckdb.connect()
    con.sql("SET TimeZone='UTC'")
    out = []

    # ---------------- MAP ----------------
    print("\n=== MAP: does the situation predict mispricing at all? (minute rows, |k|<=3, 5-55 min) ===")
    m = con.sql(BASE + " AND s.is_minute AND abs(s.k) <= 3 AND s.mins_left BETWEEN 5 AND 55").df()
    m["y"] = m["won"] - m["mid"]
    pm = walk_forward(m, "y", "map: won - mid", max_train=400_000)
    deciles(pm, m["y"].to_numpy(), m["day"].to_numpy(), "MAP (won - mid; + = YES cheap, - = NO cheap)")
    out.append(m.assign(dataset="map", pred=pm)[["dataset", "day", "t", "ticker", "k", "pred", "y"]])

    # ---------------- WING ----------------
    print("\n=== WING: which YES band at the hour's first NO fire? ===")
    w = con.sql(BASE + """ AND s.is_fire AND s.no_pick_k IS NOT NULL
        AND s.book_ask BETWEEN 0.03 AND 0.45 AND s.k * sign(s.no_pick_k) BETWEEN -1 AND 1
        QUALIFY dense_rank() OVER (PARTITION BY s.event ORDER BY s.ts) = 1""").df()
    w["toward_no"] = w["k"] * np.sign(w["no_pick_k"])
    w["y"] = w["won"] - w["book_ask"] - fee(w["book_ask"].to_numpy())
    pw = walk_forward(w, "y", "wing: YES net")
    w["pred"] = pw
    out.append(w.assign(dataset="wing")[["dataset", "day", "t", "ticker", "k", "pred", "y"]])
    ev = w[np.isfinite(w["pred"])]
    days = sorted(ev["day"].unique())

    def policy(pick):
        daily = defaultdict(float); n = 0
        for _, g in ev.groupby("snap"):
            r = pick(g)
            if r is not None:
                daily[g["day"].iloc[0]] += r["y"]; n += 1
        return daily, n

    def by_rel(rel):
        return lambda g: next((r for _, r in g.iterrows() if r["toward_no"] == rel), None)

    def by_mom(g):
        mom = g["mom"].iloc[0]
        want = 1 if mom > 0 else -1
        return next((r for _, r in g.iterrows() if r["k"] == want), None) if mom else None

    learned = lambda g: g.loc[g["pred"].idxmax()]
    learned_skip = lambda g: (lambda r: r if r["pred"] > 0 else None)(g.loc[g["pred"].idxmax()])
    rules = {"spot band (CURRENT RULE)": by_rel(0), "one toward NO band": by_rel(1),
             "one away from NO band": by_rel(-1), "one toward momentum": by_mom,
             "learned: best predicted band": learned,
             "learned: best band, skip if pred<=0": learned_skip}
    res = {k: policy(f) for k, f in rules.items()}
    print(f"  {len(ev['snap'].unique())} out-of-sample fire hours, {len(days)} days "
          f"({days[0]}..{days[-1]}); $ per 1-contract wing per hour")
    print(f"  {'policy':36} {'n':>5} {'total':>8} {'per wing':>9}")
    for k, (d, n) in res.items():
        print(f"  {k:36} {n:5d} {sum(d.values()):+8.2f} {sum(d.values()) / max(n, 1):+9.4f}")
    print(f"\n  paired vs CURRENT RULE (delta, 95% CI, day bootstrap):")
    base = res["spot band (CURRENT RULE)"][0]
    for k, (d, _) in res.items():
        if k.startswith("spot band"):
            continue
        show(k, boot({x: d.get(x, 0) - base.get(x, 0) for x in days}, days))

    # ---------------- NO ----------------
    print("\n=== NO: the bands the bot sells (first fire per NO ticker), held to settlement ===")
    n = con.sql(BASE + " AND s.is_fire AND s.is_no_pick").df()
    nb = n["book_bid"].to_numpy()
    n["y"] = (1 - n["won"]) - (1 - nb) - fee(1 - nb)
    pn = walk_forward(n, "y", "no: NO net")
    n["pred"] = pn
    out.append(n.assign(dataset="no")[["dataset", "day", "t", "ticker", "k", "pred", "y"]])
    ev = n[np.isfinite(n["pred"])]
    days = sorted(ev["day"].unique())
    allp = defaultdict(float); filt = defaultdict(float)
    for _, r in ev.iterrows():
        allp[r["day"]] += r["y"]
        if r["pred"] <= 0:
            filt[r["day"]] -= r["y"]          # delta from skipping it
    print(f"  {len(ev)} out-of-sample NO trades over {len(days)} days; take-all total "
          f"{sum(allp.values()):+.2f}, skipped by model {int((ev['pred'] <= 0).sum())}")
    show("learned skip (pred<=0) vs take all", boot(filt, days))
    deciles(ev["pred"].to_numpy(), ev["y"].to_numpy(), ev["day"].to_numpy(), "NO trades")

    import pandas as pd
    allo = pd.concat(out, ignore_index=True)
    con.register("o", allo)
    tmp = f"{PQ}/situations_oos.parquet.tmp"
    con.sql(f"COPY (SELECT * FROM o WHERE pred IS NOT NULL AND isfinite(pred)) TO '{tmp}' (FORMAT parquet)")
    os.replace(tmp, f"{PQ}/situations_oos.parquet")
    print(f"\npredictions -> {PQ}/situations_oos.parquet")


if __name__ == "__main__":
    main()
