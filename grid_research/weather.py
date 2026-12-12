"""Daily weather per BA from NOAA GHCN-Daily station observations.

Station -> nearest county centroid (Census gazetteer) -> BA via the EIA-861 county_ba
crosswalk weights. Per BA-day we aggregate (weighted by each station's county->BA weight):

  tmax_c, tmin_c        mean daily max/min temperature (deg C)
  cold_frac             share of temperature stations with TMIN <= COLD_C
  heat_frac             share with TMAX >= HEAT_C
  prcp_mm, heavy_frac   mean precipitation; share with PRCP >= HEAVY_MM
  snow_frac             share of snow-reporting stations with SNOW >= SNOW_MM
  gust_ms, wind_frac    mean fastest-2-min wind (WSF2); share with WSF2 >= WIND_MS
  n_t, n_w              station counts behind the temperature / wind numbers

These are OBSERVATIONS for day D (local station day). model.py lags them by one day for
the honest arm and uses same-day values only as a "perfect forecast" upper bound.

    .venv/bin/python3 weather.py [--from-year 2015 --to-year 2023]
"""
from __future__ import annotations

import argparse
import io
import sys
import zipfile
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent
RAW = ROOT / "data" / "weather_raw"     # downloaded files (data only)
OUT = ROOT / "data" / "store" / "weather"
LAB = ROOT / "data" / "store" / "labels"

GHCN = "https://www.ncei.noaa.gov/pub/data/ghcn/daily"
GAZ = "https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2024_Gazetteer/2024_Gaz_counties_national.zip"

COLD_C = -12.0       # ~10 F: gas wellhead / plant freeze territory (Uri, Elliott)
HEAT_C = 38.0        # ~100 F
HEAVY_MM = 50.0      # ~2 in of rain in a day
SNOW_MM = 50.0       # ~2 in of snow
WIND_MS = 20.0       # ~45 mph sustained 2-min wind
MAX_STATION_KM = 60  # drop stations farther than this from any county centroid
CORE_WT = 0.5        # tail stats use only stations whose county is mostly in the BA
ELEMENTS = ("TMAX", "TMIN", "PRCP", "SNOW", "WSF2")


def fetch(url: str, path: Path) -> Path:
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    print(f"  downloading {path.name}", file=sys.stderr)
    tmp = path.with_suffix(path.suffix + ".part")
    with requests.get(url, stream=True, timeout=600) as r:
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for c in r.iter_content(1 << 20):
                f.write(c)
    tmp.replace(path)
    return path


def stations_to_ba() -> pd.DataFrame:
    """US GHCN stations -> (station, ba, weight)."""
    st_path = fetch(f"{GHCN}/ghcnd-stations.txt", RAW / "ghcnd-stations.txt")
    st = pd.read_fwf(st_path, colspecs=[(0, 11), (12, 20), (21, 30)], names=["id", "lat", "lon"], header=None)
    st = st[st["id"].str.startswith("US")]

    z = zipfile.ZipFile(fetch(GAZ, RAW / "2024_Gaz_counties_national.zip"))
    gz = pd.read_csv(io.BytesIO(z.read(z.namelist()[0])), sep="\t", dtype={"GEOID": str})
    gz.columns = [c.strip() for c in gz.columns]
    gz["fips"] = gz["GEOID"].astype(int)

    from sklearn.neighbors import BallTree
    tree = BallTree(np.radians(gz[["INTPTLAT", "INTPTLONG"]].to_numpy()), metric="haversine")
    dist, idx = tree.query(np.radians(st[["lat", "lon"]].to_numpy()), k=1)
    st["fips"] = gz["fips"].to_numpy()[idx[:, 0]]
    st["km"] = dist[:, 0] * 6371.0
    st = st[st["km"] <= MAX_STATION_KM]

    cw = pd.read_parquet(LAB / "county_ba.parquet")[["fips", "ba", "weight"]]
    m = st.merge(cw, on="fips")
    print(f"  {m['id'].nunique():,} US stations mapped to {m['ba'].nunique()} BAs", file=sys.stderr)
    return m[["id", "ba", "weight"]]


def build_year(year: int, s2b: pd.DataFrame, con: duckdb.DuckDBPyConnection) -> Path:
    out = OUT / f"{year}.parquet"
    if out.exists():
        return out
    gz = fetch(f"{GHCN}/by_year/{year}.csv.gz", RAW / f"{year}.csv.gz")
    con.register("s2b", s2b)
    els = ",".join(f"'{e}'" for e in ELEMENTS)
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE obs AS
        SELECT column0 AS id, strptime(CAST(column1 AS VARCHAR), '%Y%m%d')::DATE AS day,
               column2 AS el, column3::DOUBLE AS v
        FROM read_csv('{gz}', header=false, all_varchar=false, columns={{
              'column0':'VARCHAR','column1':'INTEGER','column2':'VARCHAR','column3':'INTEGER',
              'column4':'VARCHAR','column5':'VARCHAR','column6':'VARCHAR','column7':'VARCHAR'}})
        WHERE column0 LIKE 'US%' AND column2 IN ({els}) AND column5 IS NULL""")   # QFLAG blank = passed QC
    con.execute(f"""
        COPY (
        WITH w AS (
          SELECT o.day, s.ba, s.weight AS wt, o.el,
                 CASE WHEN o.el IN ('TMAX','TMIN','PRCP','WSF2') THEN o.v / 10.0 ELSE o.v END AS x
          FROM obs o JOIN s2b s USING (id))
        SELECT ba, day,
          sum(wt*x) FILTER (el='TMAX') / sum(wt) FILTER (el='TMAX')                      AS tmax_c,
          sum(wt*x) FILTER (el='TMIN') / sum(wt) FILTER (el='TMIN')                      AS tmin_c,
          sum(wt*(x <= {COLD_C})::INT) FILTER (el='TMIN') / sum(wt) FILTER (el='TMIN')   AS cold_frac,
          sum(wt*(x >= {HEAT_C})::INT) FILTER (el='TMAX') / sum(wt) FILTER (el='TMAX')   AS heat_frac,
          sum(wt*x) FILTER (el='PRCP') / sum(wt) FILTER (el='PRCP')                      AS prcp_mm,
          sum(wt*(x >= {HEAVY_MM})::INT) FILTER (el='PRCP') / sum(wt) FILTER (el='PRCP') AS heavy_frac,
          sum(wt*(x >= {SNOW_MM})::INT) FILTER (el='SNOW') / sum(wt) FILTER (el='SNOW')  AS snow_frac,
          sum(wt*x) FILTER (el='WSF2') / sum(wt) FILTER (el='WSF2')                      AS gust_ms,
          sum(wt*(x >= {WIND_MS})::INT) FILTER (el='WSF2') / sum(wt) FILTER (el='WSF2')  AS wind_frac,
          -- local tails: hurricanes/derechos hit a corner of a big BA and vanish in the mean
          quantile_cont(x, 0.95) FILTER (el='WSF2' AND wt >= {CORE_WT})                AS gust_p95,
          quantile_cont(x, 0.95) FILTER (el='PRCP' AND wt >= {CORE_WT})                AS prcp_p95,
          quantile_cont(x, 0.05) FILTER (el='TMIN' AND wt >= {CORE_WT})                AS tmin_p05,
          count(*) FILTER (el='TMIN') AS n_t, count(*) FILTER (el='WSF2') AS n_w
        FROM w GROUP BY 1, 2 ORDER BY 1, 2)
        TO '{out}' (FORMAT parquet)""")
    n = con.execute(f"SELECT count(*), count(DISTINCT ba) FROM '{out}'").fetchone()
    print(f"  {year}: {n[0]:,} BA-days, {n[1]} BAs", file=sys.stderr)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from-year", type=int, default=2015)
    ap.add_argument("--to-year", type=int, default=2023)
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    s2b = stations_to_ba()
    for y in range(a.from_year, a.to_year + 1):
        con = duckdb.connect()          # fresh connection per year (DuckDB 1.5 holds pending results)
        try:
            build_year(y, s2b, con)
        finally:
            con.close()


if __name__ == "__main__":
    main()
