"""EIA-930 (Hourly Electric Grid Monitor) data access.

Two paths into the same database:

1. EIA Open Data API v2  -- api.eia.gov/v2/electricity/rto/<route>
   Every series on the Grid Monitor dashboard. Needs a free key
   (https://www.eia.gov/opendata/register.php) in EIA_API_KEY; falls back to
   DEMO_KEY, which EIA caps at ~10 requests per window -- fine for "latest
   hours", useless for history.

2. Bulk six-month CSVs -- www.eia.gov/electricity/gridmonitor/sixMonthFiles/
   Keyless, complete history from 2015-07 for BALANCE (demand, day-ahead
   forecast, net generation, total interchange, generation by fuel), plus
   INTERCHANGE (BA-to-BA) and SUBREGION files. Used to build the history store.

Usage:
    python3 grid_research/eia.py routes                      # list API routes
    python3 grid_research/eia.py api region-data --start 2026-11-15T00 --facet respondent=ERCO
    python3 grid_research/eia.py bulk                        # download + build parquet store
    python3 grid_research/eia.py bulk --kind INTERCHANGE --from-year 2024

All timestamps are stored in UTC (period = hour ENDING, as EIA reports it).
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import sys
import time
from pathlib import Path

import pandas as pd
import requests

API_BASE = "https://api.eia.gov/v2/electricity/rto"
BULK_BASE = "https://www.eia.gov/electricity/gridmonitor/sixMonthFiles"

# The pasted dashboard menu, mapped to API v2 routes.
ROUTES = {
    "region-data": "Hourly Demand, Demand Forecast, Generation, and Interchange",
    "fuel-type-data": "Hourly Generation by Energy Source",
    "region-sub-ba-data": "Hourly Demand by Subregion",
    "interchange-data": "Hourly Interchange by Neighboring Balancing Authority",
    "daily-region-data": "Daily Demand, Demand Forecast, Generation, and Interchange",
    "daily-region-sub-ba-data": "Daily Demand by Subregion",
    "daily-fuel-type-data": "Daily Generation by Energy Source",
    "daily-interchange-data": "Daily Interchange by Neighboring Balancing Authority",
}

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
RAW = DATA / "raw"          # downloaded CSVs (untrusted input, never executed)
STORE = DATA / "store"      # parquet built from RAW

PAGE = 5000                 # API v2 hard max rows per request
MAX_RETRIES = 6


# --------------------------------------------------------------------------- API
KEYCHAIN_SERVICE = "eia-api-key"


def api_key() -> str:
    """EIA_API_KEY env var, else the macOS Keychain item 'eia-api-key', else DEMO_KEY.

    Store once, outside the repo, from a real terminal:
        security add-generic-password -a "$USER" -s eia-api-key -w
    (prompts for the key; nothing lands in shell history or any file)
    """
    if os.environ.get("EIA_API_KEY"):
        return os.environ["EIA_API_KEY"]
    try:
        import subprocess
        r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    print("WARNING: no EIA key found (env EIA_API_KEY or Keychain 'eia-api-key'); "
          "using DEMO_KEY, ~10 requests/window", file=sys.stderr)
    return "DEMO_KEY"


def _get(url: str, params) -> dict:
    for attempt in range(MAX_RETRIES):
        r = requests.get(url, params=params, timeout=60)
        if r.status_code == 429 or r.status_code >= 500:
            wait = min(60 * 2 ** attempt, 900) if r.status_code == 429 else 5 * (attempt + 1)
            print(f"  HTTP {r.status_code}; sleeping {wait}s "
                  f"({'DEMO_KEY rate limit - set EIA_API_KEY' if api_key() == 'DEMO_KEY' else 'retry'})",
                  file=sys.stderr)
            time.sleep(wait)
            continue
        r.raise_for_status()
        body = r.json()
        if "response" not in body:
            raise RuntimeError(f"EIA error: {body}")
        return body["response"]
    raise RuntimeError(f"gave up after {MAX_RETRIES} retries: {url}")


def route_meta(route: str) -> dict:
    return _get(f"{API_BASE}/{route}/", {"api_key": api_key()})


def fetch(route: str, start: str | None = None, end: str | None = None,
          facets: dict[str, list[str]] | None = None,
          frequency: str | None = None) -> pd.DataFrame:
    """Pull every row of `route` matching the filter, paging 5000 at a time.

    start/end use EIA period syntax: hourly 'YYYY-MM-DDTHH' (UTC), daily 'YYYY-MM-DD'.
    """
    if route not in ROUTES:
        raise ValueError(f"unknown route {route}; one of {list(ROUTES)}")
    if frequency is None:
        frequency = "daily" if route.startswith("daily") else "hourly"
    params: list[tuple[str, str]] = [
        ("api_key", api_key()),
        ("frequency", frequency),
        ("data[0]", "value"),
        ("sort[0][column]", "period"),
        ("sort[0][direction]", "asc"),
        ("length", str(PAGE)),
    ]
    if route.startswith("daily"):
        # daily routes are split by timezone; Eastern is the dashboard default
        params.append(("facets[timezone][]", "Eastern"))
    if start:
        params.append(("start", start))
    if end:
        params.append(("end", end))
    for k, vals in (facets or {}).items():
        for v in vals:
            params.append((f"facets[{k}][]", v))

    frames, offset, total = [], 0, None
    while True:
        resp = _get(f"{API_BASE}/{route}/data/", params + [("offset", str(offset))])
        total = int(resp.get("total", 0))
        rows = resp.get("data", [])
        if rows:
            frames.append(pd.DataFrame(rows))
        offset += len(rows)
        print(f"  {route}: {offset:,}/{total:,}", file=sys.stderr)
        if not rows or offset >= total:
            break
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, ignore_index=True)
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    if not route.startswith("daily"):
        df["period"] = pd.to_datetime(df["period"], format="%Y-%m-%dT%H", utc=True)
    return df


# -------------------------------------------------------------------------- Bulk
def half_years(kind: str, from_year: int) -> list[tuple[int, str]]:
    first = {"BALANCE": (2015, "Jul_Dec"), "INTERCHANGE": (2015, "Jul_Dec"),
             "SUBREGION": (2018, "Jul_Dec")}[kind]
    today = dt.date.today()
    out = []
    for y in range(max(from_year, first[0]), today.year + 1):
        for h in ("Jan_Jun", "Jul_Dec"):
            if (y, h) < first and y == first[0]:
                continue
            if y == today.year and h == "Jul_Dec" and today.month < 7:
                continue
            out.append((y, h))
    return out


def download(kind: str, year: int, half: str, refresh: bool = False) -> Path:
    RAW.mkdir(parents=True, exist_ok=True)
    name = f"EIA930_{kind}_{year}_{half}.csv"
    path = RAW / name
    today = dt.date.today()
    current = (year == today.year and (half == "Jul_Dec") == (today.month >= 7))
    if path.exists() and not refresh and not current:
        return path
    print(f"  downloading {name}", file=sys.stderr)
    tmp = path.with_suffix(".part")
    with requests.get(f"{BULK_BASE}/{name}", stream=True, timeout=300) as r:
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    tmp.replace(path)
    return path


# Canonical names for the BALANCE columns; header wording drifts across years.
FUEL_KEYS = [
    ("coal", r"from Coal"), ("gas", r"from Natural Gas"), ("nuclear", r"from Nuclear"),
    ("oil", r"from All Petroleum"), ("hydro", r"from Hydropower"),
    ("pumped", r"from Pumped Storage"),
    ("solar_storage", r"from Solar with"), ("solar", r"from Solar"),
    ("wind_storage", r"from Wind with"), ("wind", r"from Wind"),
    ("battery", r"from Battery"), ("other_storage", r"from Other Energy Storage"),
    ("unknown_storage", r"from Unknown Energy Storage"),
    ("geothermal", r"from Geothermal"), ("other", r"from Other Fuel"),
    ("unknown", r"from Unknown Fuel"),
]


def _canon_balance(col: str) -> str | None:
    c = re.sub(r"\s+", " ", col.strip())
    if c == "Balancing Authority":
        return "ba"
    if c == "Region":
        return "region"
    if c == "UTC Time at End of Hour":
        return "utc"
    if c == "Local Time at End of Hour":
        return "local"
    # Prefer EIA's Adjusted (cleaned) series; fall back to raw when absent.
    tag = "adj" if "(Adjusted)" in c else ("imp" if "(Imputed)" in c else "raw")
    if tag == "imp":
        return None
    base = None
    if c.startswith("Demand Forecast"):
        base = "demand_fcst"
    elif c.startswith("Demand (MW)"):
        base = "demand"
    elif c.startswith("Total Interchange"):
        base = "interchange"
    elif c.startswith("Net Generation (MW) from"):
        for key, pat in FUEL_KEYS:
            if re.search(pat, c):
                base = f"ng_{key}"
                break
    elif c.startswith("Net Generation"):
        base = "net_gen"
    if base is None:
        return None
    return base if base == "demand_fcst" else f"{base}__{tag}"


def parse_balance(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path, thousands=",", low_memory=False)
    keep = {c: _canon_balance(c) for c in df.columns}
    keep = {c: n for c, n in keep.items() if n}
    df = df[list(keep)].rename(columns=keep)
    df = df.loc[:, ~df.columns.duplicated()]
    # Collapse raw/adjusted pairs: adjusted if available, else raw.
    out = df[["ba", "utc", "local"] + (["region"] if "region" in df else []) +
             (["demand_fcst"] if "demand_fcst" in df else [])].copy()
    bases = sorted({c.split("__")[0] for c in df.columns if "__" in c})
    for b in bases:
        adj, raw = df.get(f"{b}__adj"), df.get(f"{b}__raw")
        s = adj if adj is not None else raw
        if adj is not None and raw is not None:
            s = adj.where(adj.notna(), raw)
        out[b] = pd.to_numeric(s, errors="coerce")
        out[f"{b}_is_raw"] = adj.isna() if adj is not None else True
    out["demand_fcst"] = pd.to_numeric(out.get("demand_fcst"), errors="coerce")
    out["utc"] = pd.to_datetime(out["utc"], format="%m/%d/%Y %I:%M:%S %p", utc=True)
    out["local"] = pd.to_datetime(out["local"], format="%m/%d/%Y %I:%M:%S %p")
    # only keep the provenance flag for the headline series
    drop = [c for c in out.columns if c.endswith("_is_raw") and c not in
            ("demand_is_raw", "net_gen_is_raw", "interchange_is_raw")]
    return out.drop(columns=drop)


LONG_COLS = {
    "INTERCHANGE": {"Balancing Authority": "ba", "Directly Interconnected Balancing Authority": "diba",
                    "Interchange (MW)": "mw", "UTC Time at End of Hour": "utc",
                    "Local Time at End of Hour": "local", "Region": "region", "DIBA_Region": "diba_region"},
    "SUBREGION": {"Balancing Authority": "ba", "Sub-Region": "subba", "Demand (MW)": "mw",
                  "UTC Time at End of Hour": "utc", "Local Time at End of Hour": "local"},
}


def parse_long(kind: str, path: Path) -> pd.DataFrame:
    cols = LONG_COLS[kind]
    df = pd.read_csv(path, thousands=",", low_memory=False, usecols=lambda c: c.strip() in cols)
    df.columns = [cols[c.strip()] for c in df.columns]
    df["mw"] = pd.to_numeric(df["mw"], errors="coerce")
    df["utc"] = pd.to_datetime(df["utc"], format="%m/%d/%Y %I:%M:%S %p", utc=True)
    df["local"] = pd.to_datetime(df["local"], format="%m/%d/%Y %I:%M:%S %p")
    for c in ("ba", "diba", "subba", "region", "diba_region"):
        if c in df:
            df[c] = df[c].astype("category")
    return df


def build_store(kind: str = "BALANCE", from_year: int = 2015, refresh: bool = False) -> Path:
    STORE.mkdir(parents=True, exist_ok=True)
    if kind != "BALANCE":
        # Large long-format tables: one parquet per half-year (read the directory
        # with pd.read_parquet(dir)); half-year files don't overlap, no global dedup.
        outdir = STORE / kind.lower()
        outdir.mkdir(exist_ok=True)
        n = 0
        for year, half in half_years(kind, from_year):
            try:
                p = download(kind, year, half, refresh)
            except requests.HTTPError as e:
                print(f"  skip {kind} {year} {half}: {e}", file=sys.stderr)
                continue
            df = parse_long(kind, p)
            key = ["ba", "diba" if kind == "INTERCHANGE" else "subba", "utc"]
            df = df.drop_duplicates(key, keep="last")
            df.to_parquet(outdir / f"{year}_{half}.parquet", index=False)
            n += len(df)
            print(f"  parsed {p.name}: {len(df):,} rows", file=sys.stderr)
        print(f"wrote {outdir}/ ({n:,} rows)", file=sys.stderr)
        return outdir
    parts = []
    for year, half in half_years(kind, from_year):
        try:
            p = download(kind, year, half, refresh)
        except requests.HTTPError as e:
            print(f"  skip {kind} {year} {half}: {e}", file=sys.stderr)
            continue
        parts.append(parse_balance(p))
        print(f"  parsed {p.name}: {len(parts[-1]):,} rows", file=sys.stderr)
    df = pd.concat(parts, ignore_index=True)
    df = df.drop_duplicates(["ba", "utc"], keep="last").sort_values(["ba", "utc"])
    out = STORE / "balance.parquet"
    df.to_parquet(out, index=False)
    print(f"wrote {out} ({len(df):,} rows)", file=sys.stderr)
    return out


# --------------------------------------------------------------------------- CLI
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("routes")
    a = sub.add_parser("api")
    a.add_argument("route", choices=list(ROUTES))
    a.add_argument("--start")
    a.add_argument("--end")
    a.add_argument("--facet", action="append", default=[], help="key=value, repeatable")
    a.add_argument("--out", help="write parquet here (default: print head)")
    b = sub.add_parser("bulk")
    b.add_argument("--kind", default="BALANCE", choices=["BALANCE", "INTERCHANGE", "SUBREGION"])
    b.add_argument("--from-year", type=int, default=2015)
    b.add_argument("--refresh", action="store_true")
    args = ap.parse_args()

    if args.cmd == "routes":
        for r, desc in ROUTES.items():
            m = route_meta(r)
            print(f"{r:26s} {m.get('startPeriod')} -> {m.get('endPeriod')}  "
                  f"facets={[f['id'] for f in m['facets']]}  # {desc}")
    elif args.cmd == "api":
        facets: dict[str, list[str]] = {}
        for f in args.facet:
            k, v = f.split("=", 1)
            facets.setdefault(k, []).append(v)
        df = fetch(args.route, args.start, args.end, facets)
        if args.out:
            df.to_parquet(args.out, index=False)
            print(f"wrote {args.out} ({len(df):,} rows)")
        else:
            print(df.tail(20).to_string())
    elif args.cmd == "bulk":
        build_store(args.kind, args.from_year, args.refresh)


if __name__ == "__main__":
    main()
