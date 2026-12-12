"""Grid stress / load-shed exploration on the EIA-930 BALANCE store.

Core idea: EIA-930 "Demand" is load actually SERVED. When an operator sheds
firm load (rotating outages) or the network is physically broken (storm
damage), served demand falls well below the day-ahead forecast. So a sustained
served-vs-forecast shortfall is the observable fingerprint of a shutdown.

    python3 grid_research/stress.py events       # detect shortfall episodes, check known blackouts
    python3 grid_research/stress.py precursors   # what the grid looked like before known events
    python3 grid_research/stress.py headroom     # per-BA peak-demand trend and headroom
    python3 grid_research/stress.py now          # latest week vs each BA's own history

No look-ahead: every "history" baseline (rolling max demand, percentiles) uses
only hours strictly before the hour being scored.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

STORE = Path(__file__).resolve().parent / "data" / "store" / "balance.parquet"

# ---- detector thresholds (tunable; documented, not inline magic) ----
SHORTFALL_FRAC = 0.10        # served demand at least 10% below day-ahead forecast
MIN_EPISODE_HOURS = 3        # sustained, not a one-hour blip
GAP_HOURS = 1                # bridge single unflagged hours inside an episode
HIGH_LOAD_FRAC = 0.80        # "scarcity" class: forecast >= 80% of trailing-year peak
SUSPECT_FRAC = 0.35          # served < 35% of forecast -> probably a data glitch, not shed
TRAIL_HOURS = 24 * 365       # trailing window for peak-demand baselines
MIN_BA_PEAK_MW = 1000        # ignore tiny BAs (noise dominates)
BIAS_DAYS = 14               # trailing window for each BA's own forecast bias

# ---- precursor alarm (per BA-hour); thresholds set from Elliott/Uri, then base-rated ----
ALARM_TIGHT = 0.93           # load >= 93% of trailing-year peak
ALARM_UNDERFCST = 0.05       # load >= 5% above (bias-corrected) day-ahead forecast
ALARM_IMPORT = 0.15          # >= 15% of load met by net imports
ALARM_FIRM_DROP = 0.85       # coal+gas+nuclear output < 85% of its prior-24h best

# Documented firm-load-shed / major outage events (ground truth for the detector).
KNOWN_EVENTS = [
    ("CISO", "2020-08-14", "2020-08-16", "CAISO rotating outages, west heat wave (~1 GW)"),
    ("ERCO", "2021-02-14", "2021-02-19", "Winter Storm Uri, ERCOT shed up to ~20 GW"),
    ("SWPP", "2021-02-15", "2021-02-17", "Winter Storm Uri, SPP rotating outages"),
    ("MISO", "2021-02-15", "2021-02-17", "Winter Storm Uri, MISO South load shed"),
    ("TVA",  "2022-12-23", "2022-12-25", "Winter Storm Elliott, TVA rolling blackouts"),
    ("DUK",  "2022-12-23", "2022-12-25", "Winter Storm Elliott, Duke Carolinas rolling blackouts"),
    ("CPLE", "2022-12-23", "2022-12-25", "Winter Storm Elliott, Duke Progress rolling blackouts"),
    ("MISO", "2021-08-29", "2021-09-03", "Hurricane Ida, New Orleans transmission collapse"),
    ("ERCO", "2024-07-08", "2024-07-12", "Hurricane Beryl, Houston distribution outages"),
]


def load() -> pd.DataFrame:
    df = pd.read_parquet(STORE)
    df = df[df["ba"].notna()].sort_values(["ba", "utc"]).reset_index(drop=True)
    for c in ("demand", "demand_fcst"):
        df.loc[df[c] <= 0, c] = np.nan
    # trailing-year peak of SERVED demand, strictly before this hour
    df["peak_trail"] = (df.groupby("ba")["demand"]
                          .transform(lambda s: s.shift(1).rolling(TRAIL_HOURS, min_periods=24 * 60).max()))
    return features(df)


def features(df: pd.DataFrame) -> pd.DataFrame:
    """Hourly stress features. Every baseline is shifted: only prior hours."""
    d = df.copy()
    g = d.groupby("ba", sort=False)
    d["ratio"] = d["demand"] / d["demand_fcst"]
    # Each BA's own forecast bias over the prior BIAS_DAYS (SWPP's 2025 reporting
    # break moved its ratio from ~1.00 to ~0.90; raw ratio would call that a shed).
    d["bias"] = g["ratio"].transform(
        lambda s: s.shift(1).rolling(24 * BIAS_DAYS, min_periods=24 * 3).median())
    d["fcst_miss"] = d["ratio"] / d["bias"] - 1          # +: load above forecast
    d["tight"] = d["demand"] / d["peak_trail"]            # >1: new trailing-year record
    d["import_share"] = (-d["interchange"]) / d["demand"]  # EIA TI>0 = net export
    firm = d[["ng_coal", "ng_gas", "ng_nuclear"]].sum(axis=1, min_count=1)
    d["firm"] = firm
    d["firm_ratio"] = firm / g["firm"].transform(
        lambda s: s.shift(1).rolling(24, min_periods=12).max())  # vs best of prior 24h
    return d


def detect(df: pd.DataFrame) -> pd.DataFrame:
    d = df[["ba", "utc", "local", "demand", "demand_fcst", "peak_trail", "ratio", "bias", "fcst_miss"]].copy()
    d["short_mw"] = d["demand_fcst"] * d["bias"] - d["demand"]   # vs bias-corrected forecast
    d["flag"] = (d["fcst_miss"] < -SHORTFALL_FRAC) & d["peak_trail"].ge(MIN_BA_PEAK_MW)

    eps = []
    for ba, g in d[d["flag"]].groupby("ba"):
        t = g["utc"]
        new = t.diff().gt(pd.Timedelta(hours=1 + GAP_HOURS))
        for _, e in g.groupby(new.cumsum()):
            hours = len(e)
            if hours < MIN_EPISODE_HOURS:
                continue
            i = e["short_mw"].idxmax()
            eps.append(dict(
                ba=ba, start=e["utc"].iloc[0], end=e["utc"].iloc[-1], hours=hours,
                local_start=e["local"].iloc[0],
                peak_short_mw=e.loc[i, "short_mw"],
                peak_short_pct=-e.loc[i, "fcst_miss"],
                min_ratio=1 + e["fcst_miss"].min(),
                short_mwh=e["short_mw"].sum(),
                fcst_vs_peak=(e["demand_fcst"] / e["peak_trail"]).max(),
            ))
    ep = pd.DataFrame(eps)
    if ep.empty:
        return ep
    ep["high_load"] = ep["fcst_vs_peak"] >= HIGH_LOAD_FRAC
    ep["suspect_glitch"] = ep["min_ratio"] < SUSPECT_FRAC
    return ep.sort_values("short_mwh", ascending=False).reset_index(drop=True)


def match_known(ep: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for ba, a, b, desc in KNOWN_EVENTS:
        a_, b_ = pd.Timestamp(a, tz="UTC"), pd.Timestamp(b, tz="UTC")
        hit = ep[(ep["ba"] == ba) & (ep["end"] >= a_) & (ep["start"] <= b_)]
        rows.append(dict(ba=ba, window=f"{a}..{b}", event=desc, detected=not hit.empty,
                         hours=int(hit["hours"].sum()) if not hit.empty else 0,
                         peak_short_mw=hit["peak_short_mw"].max() if not hit.empty else np.nan,
                         rank=int(hit.index.min()) + 1 if not hit.empty else None))
    return pd.DataFrame(rows)


def cmd_events(df: pd.DataFrame) -> None:
    ep = detect(df)
    out = STORE.parent / "episodes.parquet"
    ep.to_parquet(out, index=False)
    print(f"{len(ep):,} shortfall episodes (>= {MIN_EPISODE_HOURS}h, served < "
          f"{1 - SHORTFALL_FRAC:.0%} of forecast) -> {out}\n")
    print("Known events vs detector:")
    print(match_known(ep).to_string(index=False))
    clean = ep[~ep["suspect_glitch"] & ep["high_load"]]
    print(f"\nTop high-load, non-glitch episodes ({len(clean)} total):")
    cols = ["ba", "local_start", "hours", "peak_short_mw", "peak_short_pct", "short_mwh", "fcst_vs_peak"]
    print(clean[cols].head(40).to_string(index=False, float_format=lambda x: f"{x:,.2f}"))
    print("\nEpisodes per BA (all classes):")
    print(ep.groupby("ba").agg(n=("hours", "size"), glitch=("suspect_glitch", "sum"),
                               high_load=("high_load", "sum"))
            .sort_values("n", ascending=False).head(20).to_string())


FEATS = ["tight", "fcst_miss", "import_share", "firm_ratio"]


def alarm(d: pd.DataFrame) -> pd.Series:
    """Load near its record AND at least one way the supply side is being surprised."""
    return d["tight"].ge(ALARM_TIGHT) & (
        d["fcst_miss"].ge(ALARM_UNDERFCST) | d["import_share"].ge(ALARM_IMPORT)
        | d["firm_ratio"].le(ALARM_FIRM_DROP))


def cmd_precursors(df: pd.DataFrame) -> None:
    print("Stress features in the 48h BEFORE each known event start and during it")
    print("(tight = load/trailing-yr peak; fcst_miss = load vs bias-corrected forecast;")
    print(" import_share = net imports/load; firm_ratio = coal+gas+nuclear vs prior-24h best)\n")
    rows = []
    for ba, a, b, desc in KNOWN_EVENTS:
        a_, b_ = pd.Timestamp(a, tz="UTC"), pd.Timestamp(b, tz="UTC")
        g = df[df["ba"] == ba]
        pre = g[(g["utc"] >= a_ - pd.Timedelta(hours=48)) & (g["utc"] < a_)]
        dur = g[(g["utc"] >= a_) & (g["utc"] <= b_)]
        rows.append(dict(ba=ba, start=a, event=desc[:38],
                         tight_max=dur["tight"].max(), miss_max=dur["fcst_miss"].max(),
                         miss_min=dur["fcst_miss"].min(), import_max=dur["import_share"].max(),
                         firm_min=dur["firm_ratio"].min(),
                         alarm_h_pre=int(alarm(pre).sum()), alarm_h_dur=int(alarm(dur).sum())))
    print(pd.DataFrame(rows).to_string(index=False, float_format=lambda x: f"{x:,.2f}"))

    # Base rate: how often does the alarm fire on days with NO known event?
    big = df[df["peak_trail"].ge(MIN_BA_PEAK_MW)].copy()
    big["alarm"] = alarm(big)
    big["day"] = big["utc"].dt.floor("D")
    days = big.groupby(["ba", "day"])["alarm"].sum().reset_index()
    ev_days = set()
    for ba, a, b, _ in KNOWN_EVENTS:
        for dday in pd.date_range(a, b, freq="D", tz="UTC"):
            ev_days.add((ba, dday))
    days["event"] = [(r.ba, r.day) in ev_days for r in days.itertuples()]
    for k in (1, 3, 6):
        fired = days["alarm"] >= k
        tp = (fired & days["event"]).sum()
        print(f"\nalarm >= {k}h in a day: fires on {fired.sum():,} of {len(days):,} BA-days "
              f"({fired.mean():.2%}); catches {tp}/{days['event'].sum()} known event-days; "
              f"precision {tp / max(fired.sum(), 1):.2%}")
    print("\nBA-days with alarm >= 6h, by BA (top 15):")
    print(days[days["alarm"] >= 6].groupby("ba").size().sort_values(ascending=False).head(15).to_string())


def cmd_headroom(df: pd.DataFrame) -> None:
    big = df[df["peak_trail"].ge(MIN_BA_PEAK_MW)].copy()
    big["year"] = big["local"].dt.year
    pk = big.pivot_table(index="ba", columns="year", values="demand", aggfunc="max")
    yrs = [y for y in pk.columns if y >= 2019]
    pk = pk[yrs]
    base = pk[[y for y in yrs if y <= 2021]].max(axis=1)
    out = pd.DataFrame({
        "peak_2019_21": base,
        "peak_2025": pk.get(2025), "peak_2026": pk.get(2026),
        "growth_vs_2019_21": pk[[y for y in yrs if y >= 2025]].max(axis=1) / base - 1,
    })
    # firm generation capacity proxy: best hour of coal+gas+nuclear+hydro in the year
    big["dispatchable"] = big[["ng_coal", "ng_gas", "ng_nuclear", "ng_hydro"]].sum(axis=1, min_count=1)
    disp = big.pivot_table(index="ba", columns="year", values="dispatchable", aggfunc="max")
    out["max_dispatchable_2025_26"] = disp[[y for y in disp.columns if y >= 2025]].max(axis=1)
    out["peak_over_dispatchable"] = (out[["peak_2025", "peak_2026"]].max(axis=1)
                                     / out["max_dispatchable_2025_26"])
    imp = big[big["year"] >= 2025].groupby("ba")["import_share"].quantile(0.99)
    out["import_share_p99"] = imp
    out = out[out["peak_2019_21"] > 3000].sort_values("growth_vs_2019_21", ascending=False)
    print("Peak-demand growth and structural headroom, BAs with peak > 3 GW")
    print("(peak_over_dispatchable > 1: peak load exceeds the most this BA's own coal/gas/nuclear/hydro")
    print(" has ever delivered in one hour since 2025 -> relies on wind/solar/storage/imports at peak)\n")
    print(out.to_string(float_format=lambda x: f"{x:,.2f}"))


def cmd_now(df: pd.DataFrame) -> None:
    end = df["utc"].max()
    recent = df[(df["utc"] > end - pd.Timedelta(days=7)) & df["peak_trail"].ge(MIN_BA_PEAK_MW)]
    agg = recent.groupby("ba").agg(
        last=("utc", "max"), tight_max=("tight", "max"), miss_max=("fcst_miss", "max"),
        miss_min=("fcst_miss", "min"), import_max=("import_share", "max"),
        firm_min=("firm_ratio", "min"))
    agg["alarm_h"] = recent.assign(a=alarm(recent)).groupby("ba")["a"].sum()
    print(f"Last 7 days to {end:%Y-%m-%d %H:%M} UTC, sorted by alarm hours then tightness\n")
    print(agg.sort_values(["alarm_h", "tight_max"], ascending=False).head(25)
             .to_string(float_format=lambda x: f"{x:,.2f}"))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["events", "precursors", "headroom", "now"])
    args = ap.parse_args()
    df = load()
    print(f"loaded {len(df):,} rows, {df['ba'].nunique()} BAs, "
          f"{df['utc'].min():%Y-%m-%d} .. {df['utc'].max():%Y-%m-%d %H:%M} UTC\n", file=sys.stderr)
    {"events": cmd_events, "precursors": cmd_precursors, "headroom": cmd_headroom, "now": cmd_now}[args.cmd](df)


if __name__ == "__main__":
    main()
