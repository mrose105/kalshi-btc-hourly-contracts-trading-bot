"""Can grid-operations data predict the onset of a larger blackout tomorrow?

Unit: BA x UTC day D. Target: onset of a large outage on D
    peak share of BA customers out on D >= THRESH  and  < THRESH on D-1.
Predictors: only information available by the end of D-1 -- the prior day's EIA-930
actuals plus the day-ahead demand forecast for D (published before D).

Out-of-time test: train 2015-2020, test 2021-2023 (Uri, Elliott are in test).
Question answered: do grid features beat "climatology" (BA + month only)?

    .venv/bin/python3 model.py [--thresh 0.02] [--seed 7]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.inspection import permutation_importance
from sklearn.metrics import average_precision_score, roc_auc_score

import stress

ROOT = Path(__file__).resolve().parent
LAB = ROOT / "data" / "store" / "labels"

TRAIN_YEARS = range(2015, 2021)
TEST_YEARS = range(2021, 2024)
BOOT_N = 500                   # block-bootstrap resamples for the AUC/AP difference
BOOT_BLOCK = "W"               # resample whole weeks (outages cluster in time)

GRID_FEATS = [
    "fcst_tight",      # tomorrow's forecast peak / trailing-year actual peak
    "fcst_jump",       # tomorrow's forecast peak / today's actual peak
    "fcst_anom",       # tomorrow's forecast peak / trailing-30-day mean daily peak
    "tight_max",       # today's peak load / trailing-year peak
    "miss_max", "miss_min",   # today's worst under/over-forecast (bias corrected)
    "import_max",      # today's max net-import share of load
    "firm_min",        # today's worst coal+gas+nuclear drop vs prior 24h best
    "firm_share",      # today's coal+gas+nuclear share of generation
]
WX_BASE = ["tmax_c", "tmin_c", "cold_frac", "heat_frac", "prcp_mm", "heavy_frac", "snow_frac",
           "gust_ms", "wind_frac", "gust_p95", "prcp_p95", "tmin_p05", "tmin_anom", "tmax_anom"]
WX_LAG = [f"wx1_{c}" for c in WX_BASE]     # observed on D-1: known before D (honest)
WX_SAME = [f"wx0_{c}" for c in WX_BASE]    # observed on D: stands in for a perfect day-ahead forecast
WEATHER = ROOT / "data" / "store" / "weather"

# Baseline = what you'd know with no grid data: which BA, season, and today's outage
# level (out_today; below the threshold by construction). Grid features must beat THIS.
BASE_FEATS = ["ba_code", "month_sin", "month_cos", "out_today"]


def daily_frame() -> pd.DataFrame:
    f = stress.load()
    f["day"] = f["utc"].dt.floor("D")
    f["gen_total"] = f["net_gen"].where(f["net_gen"] > 0)
    g = f.groupby(["ba", "day"])
    d = g.agg(peak=("demand", "max"), fcst_peak=("demand_fcst", "max"), peak_trail=("peak_trail", "last"),
              tight_max=("tight", "max"), miss_max=("fcst_miss", "max"), miss_min=("fcst_miss", "min"),
              import_max=("import_share", "max"), firm_min=("firm_ratio", "min"),
              firm=("firm", "sum"), gen=("gen_total", "sum")).reset_index()
    d["firm_share"] = d["firm"] / d["gen"]
    d = d.sort_values(["ba", "day"])
    gb = d.groupby("ba")
    # Everything below is "as of end of D-1", aligned onto row D.
    d["fcst_tight"] = d["fcst_peak"] / gb["peak_trail"].shift(1)
    d["fcst_jump"] = d["fcst_peak"] / gb["peak"].shift(1)
    d["fcst_anom"] = d["fcst_peak"] / gb["peak"].transform(lambda s: s.shift(1).rolling(30, min_periods=10).mean())
    for c in ("tight_max", "miss_max", "miss_min", "import_max", "firm_min", "firm_share"):
        d[c] = gb[c].shift(1)
    return d.drop(columns=["peak", "fcst_peak", "peak_trail", "firm", "gen"])


def labels(thresh: float) -> pd.DataFrame:
    o = pd.read_parquet(LAB / "outage_ba_hour.parquet")
    o["day"] = o["utc"].dt.tz_convert("UTC").dt.floor("D")
    pk = o.groupby(["ba", "day"])["frac_out"].max().rename("out").reset_index()
    ev = pd.read_parquet(LAB / "doe417_events.parquet")
    ev = ev[ev["cause"].isin(["supply", "winter"]) & ev["main_ba"].notna()]
    ev["day"] = ev["first_out_utc"].dt.floor("D")
    sup = set(zip(ev["main_ba"], ev["day"]))
    pk["supply_event"] = [(b, dd) in sup for b, dd in zip(pk["ba"], pk["day"])]
    return pk


def build(thresh: float) -> pd.DataFrame:
    d = daily_frame()
    lab = labels(thresh)
    d = d.merge(lab, on=["ba", "day"], how="left")
    d["year"] = d["day"].dt.year
    d = d[d["year"].between(min(TRAIN_YEARS), max(TEST_YEARS))]
    # Only BAs present in the label crosswalk; a missing label-day there = no customers out.
    d = d[d["ba"].isin(lab["ba"].unique())].copy()
    d["out"] = d["out"].fillna(0.0)
    d["supply_event"] = d["supply_event"].fillna(False).astype(bool)
    d = d.sort_values(["ba", "day"])
    d["out_today"] = d.groupby("ba")["out"].shift(1)
    d["y"] = (d["out"] >= thresh) & (d["out_today"] < thresh)
    d = d[d["out_today"].notna()]
    if WEATHER.exists():
        w = pd.read_parquet(WEATHER)
        w["day"] = pd.to_datetime(w["day"]).dt.tz_localize("UTC")   # station local day ~ UTC day (5-8 h skew)
        cols = [c for c in WX_BASE if c in w.columns]
        d = d.merge(w[["ba", "day"] + cols].rename(columns={c: f"wx0_{c}" for c in cols}),
                    on=["ba", "day"], how="left")
        lag = w[["ba", "day"] + cols].copy()
        lag["day"] = lag["day"] + pd.Timedelta(days=1)
        d = d.merge(lag.rename(columns={c: f"wx1_{c}" for c in cols}), on=["ba", "day"], how="left")
    m = d["day"].dt.month
    d["month_sin"], d["month_cos"] = np.sin(2 * np.pi * m / 12), np.cos(2 * np.pi * m / 12)
    d["ba_code"] = d["ba"].astype("category").cat.codes
    return d


def add_anomalies(tr: pd.DataFrame, te: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Temperature anomaly vs the BA's own (BA, month) normal, estimated on TRAIN years only."""
    tr, te = tr.copy(), te.copy()
    for pre in ("wx0_", "wx1_"):
        for v in ("tmin_c", "tmax_c"):
            c = pre + v
            if c not in tr:
                continue
            norm = tr.groupby(["ba", tr["day"].dt.month])[c].mean()
            for df in (tr, te):
                key = pd.MultiIndex.from_arrays([df["ba"], df["day"].dt.month])
                df[pre + v.replace("_c", "_anom")] = df[c].to_numpy() - norm.reindex(key).to_numpy()
    return tr, te


def fit(train: pd.DataFrame, feats: list[str], seed: int) -> HistGradientBoostingClassifier:
    clf = HistGradientBoostingClassifier(
        max_iter=300, learning_rate=0.05, max_leaf_nodes=15, min_samples_leaf=40,
        l2_regularization=1.0, categorical_features=[feats.index("ba_code")],
        class_weight="balanced", random_state=seed)
    return clf.fit(train[feats], train["y"])


def block_boot(test: pd.DataFrame, p_a: np.ndarray, p_b: np.ndarray, seed: int):
    rng = np.random.default_rng(seed)
    blk = test["day"].dt.tz_localize(None).dt.to_period(BOOT_BLOCK).astype(str).to_numpy()
    ub = np.unique(blk)
    idx = {b: np.flatnonzero(blk == b) for b in ub}
    y = test["y"].to_numpy()
    da, dp = [], []
    for _ in range(BOOT_N):
        s = np.concatenate([idx[b] for b in rng.choice(ub, len(ub))])
        if y[s].sum() == 0:
            continue
        da.append(roc_auc_score(y[s], p_b[s]) - roc_auc_score(y[s], p_a[s]))
        dp.append(average_precision_score(y[s], p_b[s]) - average_precision_score(y[s], p_a[s]))
    return np.array(da), np.array(dp)


def report(name: str, y: np.ndarray, p: np.ndarray) -> None:
    order = np.argsort(-p)
    k1, k5 = max(1, len(p) // 100), max(1, len(p) // 20)
    print(f"  {name:22s} AUC {roc_auc_score(y, p):.3f}   AP {average_precision_score(y, p):.4f} "
          f"(base {y.mean():.4f})   prec@top1% {y[order[:k1]].mean():.3f}   "
          f"recall@top5% {y[order[:k5]].sum() / max(y.sum(), 1):.2f}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--thresh", type=float, default=0.02)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()

    d = build(a.thresh)
    tr, te = d[d["year"].isin(TRAIN_YEARS)], d[d["year"].isin(TEST_YEARS)]
    print(f"\nTarget: onset of >= {a.thresh:.0%} of BA customers out (UTC day).  "
          f"{d['ba'].nunique()} BAs.")
    print(f"train {tr['day'].min():%Y-%m-%d}..{tr['day'].max():%Y-%m-%d}: {len(tr):,} BA-days, {int(tr['y'].sum())} onsets")
    print(f"test  {te['day'].min():%Y-%m-%d}..{te['day'].max():%Y-%m-%d}: {len(te):,} BA-days, {int(te['y'].sum())} onsets "
          f"({int((te['y'] & te['supply_event']).sum())} with a DOE-417 supply/winter event)\n")

    tr, te = add_anomalies(tr, te)
    has_wx = "wx1_tmin_c" in te
    arms = {"baseline (BA+month+out)": BASE_FEATS, "+ grid": BASE_FEATS + GRID_FEATS}
    if has_wx:
        arms |= {"+ weather D-1 (honest)": BASE_FEATS + WX_LAG,
                 "+ weather D-1 + grid": BASE_FEATS + WX_LAG + GRID_FEATS,
                 "+ weather D (upper bnd)": BASE_FEATS + WX_LAG + WX_SAME,
                 "+ weather D + grid": BASE_FEATS + WX_LAG + WX_SAME + GRID_FEATS}
    y = te["y"].to_numpy()
    preds, models = {}, {}
    print("Out-of-time test 2021-2023, all onsets:")
    for name, feats in arms.items():
        models[name] = fit(tr, feats, a.seed)
        preds[name] = models[name].predict_proba(te[feats])[:, 1]
        report(name, y, preds[name])
    print("\nPaired differences (weekly block bootstrap, 95% CI):")
    pairs = [("+ grid", "baseline (BA+month+out)")]
    if has_wx:
        pairs += [("+ weather D-1 (honest)", "baseline (BA+month+out)"),
                  ("+ weather D-1 + grid", "+ weather D-1 (honest)"),
                  ("+ weather D (upper bnd)", "baseline (BA+month+out)"),
                  ("+ weather D + grid", "+ weather D (upper bnd)")]
    for b_, a_ in pairs:
        da, dp = block_boot(te, preds[a_], preds[b_], a.seed)
        print(f"  {b_:24s} vs {a_:24s} dAUC {da.mean():+.3f} [{np.percentile(da, 2.5):+.3f}, {np.percentile(da, 97.5):+.3f}]  "
              f"dAP {dp.mean():+.4f} [{np.percentile(dp, 2.5):+.4f}, {np.percentile(dp, 97.5):+.4f}]")

    best = "+ weather D (upper bnd)" if has_wx else "+ grid"
    full, pf = models[best], preds[best]
    feats_best = arms[best]
    print("\nPermutation importance on test (drop in AP when shuffled):")
    print(f"(model: {best})")
    pi = permutation_importance(full, te[feats_best], y, scoring="average_precision",
                                n_repeats=5, random_state=a.seed)
    imp = pd.Series(pi.importances_mean, index=feats_best).sort_values(ascending=False)
    print(imp.head(15).round(4).to_string())

    te = te.assign(p=pf)
    print(f"\nKnown events ({best}): model's rank of that BA-day among all test BA-days (1 = most alarming):")
    te["rank"] = te["p"].rank(ascending=False).astype(int)
    for ba, s, e, desc in stress.KNOWN_EVENTS:
        w = te[(te["ba"] == ba) & te["day"].between(pd.Timestamp(s, tz="UTC"), pd.Timestamp(e, tz="UTC"))]
        if w.empty:
            continue
        r = w.loc[w["p"].idxmax()]
        print(f"  {ba:5s} {desc[:45]:45s} best rank {r['rank']:>6,} / {len(te):,}  "
              f"on {r['day']:%Y-%m-%d}  out that day {r['out']:.1%}  onset={bool(r['y'])}")
    out = ROOT / "data" / "store" / "model_test_scores.parquet"
    te = te.assign(**{f"p_{k.split('(')[0].strip('+ ').replace(' ', '_')}": v for k, v in preds.items()})
    te.drop(columns=["rank"]).to_parquet(out, index=False)
    print(f"\nscores -> {out}")


if __name__ == "__main__":
    main()
