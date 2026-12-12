"""Outage labels: EAGLE-I county outages + DOE-417 events, mapped to EIA-930 BAs.

Sources (in data/labels/, downloaded once):
  Outage_Dataset/   PNNL "Event-correlated Outage Dataset in America" (OEDI 6458), 2014-2023
                    *_merged.csv       county outage episodes (start UTC, hours, customers)
                    *_with_events.csv  same, matched to DOE-417 disturbance reports
  eia861/           EIA-861 2024: utility service-territory counties + BA code + customers

County -> BA crosswalk: each utility's customers (per state) are spread evenly over the
counties it serves, then summed per (county, BA). weight = share of the county's
customers in that BA. Approximate: the even spread is the main error source.

    .venv/bin/python3 labels.py      # writes data/store/labels/*.parquet
"""
from __future__ import annotations

import glob
import re
import sys
from pathlib import Path

import duckdb
import pandas as pd

ROOT = Path(__file__).resolve().parent
LAB = ROOT / "data" / "labels"
OUT = ROOT / "data" / "store" / "labels"

STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia",
    "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}


def norm_county(s: str) -> str:
    s = str(s).lower().replace("saint ", "st ").replace("st. ", "st ").replace("ste. ", "ste ")
    s = re.sub(r"\b(county|parish|borough|census area|city and borough|municipality)\b", "", s)
    return re.sub(r"[^a-z]", "", s)


def crosswalk() -> pd.DataFrame:
    st = pd.read_excel(LAB / "eia861" / "Service_Territory_2024.xlsx")
    st = st.rename(columns={"Utility Number": "util", "State": "st", "County": "county"})
    cu = pd.read_excel(LAB / "eia861" / "Sales_Ult_Cust_2024.xlsx", header=2)
    cu = cu.rename(columns={"Utility Number": "util", "State": "st", "BA Code": "ba",
                            "Service Type": "stype", "Count.4": "customers"})
    # Bundled + Delivery = the wires company; Energy-only retailers would double count.
    cu = cu[cu["stype"].isin(["Bundled", "Delivery"]) & cu["ba"].notna()]
    cu["customers"] = pd.to_numeric(cu["customers"], errors="coerce").fillna(0)
    cu = cu.groupby(["util", "st", "ba"], as_index=False)["customers"].sum()

    st["ckey"] = st["county"].map(norm_county)
    n = st.groupby(["util", "st"])["ckey"].transform("nunique")
    st["share"] = 1.0 / n
    m = st.merge(cu, on=["util", "st"])
    m["cust_in_county"] = m["customers"] * m["share"]
    cw = m.groupby(["st", "ckey", "ba"], as_index=False)["cust_in_county"].sum()

    # attach FIPS from EAGLE-I's own county list
    fips = pd.concat(pd.read_csv(f, usecols=["fips", "state", "county"])
                     for f in glob.glob(str(LAB / "Outage_Dataset" / "eaglei_outages_20??_merged.csv")))
    fips = fips.drop_duplicates("fips")
    inv = {v: k for k, v in STATES.items()}
    fips["st"] = fips["state"].map(inv)
    fips["ckey"] = fips["county"].map(norm_county)
    cw = cw.merge(fips[["fips", "st", "ckey"]], on=["st", "ckey"], how="inner")
    cw["weight"] = cw["cust_in_county"] / cw.groupby("fips")["cust_in_county"].transform("sum")
    matched = cw["fips"].nunique() / fips["fips"].nunique()
    print(f"crosswalk: {cw['fips'].nunique():,} of {fips['fips'].nunique():,} EAGLE-I counties "
          f"matched ({matched:.1%}); {cw['ba'].nunique()} BAs", file=sys.stderr)
    # BA customer totals straight from sales data: ERCOT retail providers have no
    # territory counties, so summing the crosswalk would undercount ERCO ~3x.
    tot = cu.groupby("ba", as_index=False)["customers"].sum().rename(columns={"customers": "ba_customers"})
    return cw[["fips", "st", "ba", "cust_in_county", "weight"]], tot


def build() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    cw, tot = crosswalk()
    cw.to_parquet(OUT / "county_ba.parquet", index=False)

    con = duckdb.connect()
    merged = str(LAB / "Outage_Dataset" / "eaglei_outages_20??_merged.csv")
    events = [f for f in glob.glob(str(LAB / "Outage_Dataset" / "eaglei_outages_with_events_20??.csv"))]
    con.execute(f"""
        CREATE TABLE ep AS
        SELECT fips::INT fips, start_time::TIMESTAMP AS t0, duration::DOUBLE AS hours,
               mean_customers::DOUBLE AS cust, max_customers::DOUBLE AS cust_max
        FROM read_csv_auto('{merged}', union_by_name=true)
        WHERE duration > 0 AND mean_customers > 0""")
    con.register("cw", cw)
    # Expand each county outage episode to the clock hours it touches (UTC, hour-ending
    # like EIA-930), spread over BAs by crosswalk weight.
    con.execute("""
        CREATE TABLE ba_hour AS
        WITH hrs AS (
          SELECT fips, cust, unnest(generate_series(
                   date_trunc('hour', t0) + INTERVAL 1 HOUR,
                   date_trunc('hour', t0 + to_microseconds((hours * 3600e6)::BIGINT)) + INTERVAL 1 HOUR,
                   INTERVAL 1 HOUR)) AS utc
          FROM ep)
        SELECT cw.ba, hrs.utc, sum(hrs.cust * cw.weight) AS cust_out
        FROM hrs JOIN cw ON hrs.fips = cw.fips
        GROUP BY 1, 2""")
    con.register("tot", tot)
    con.execute(f"""COPY (SELECT b.ba, b.utc AT TIME ZONE 'UTC' AS utc, b.cust_out, t.ba_customers,
                         b.cust_out / t.ba_customers AS frac_out
                  FROM ba_hour b JOIN tot t USING (ba) ORDER BY 1, 2)
                  TO '{OUT}/outage_ba_hour.parquet' (FORMAT parquet)""")
    n = con.execute(f"SELECT count(*), count(DISTINCT ba) FROM '{OUT}/outage_ba_hour.parquet'").fetchone()
    print(f"outage_ba_hour: {n[0]:,} BA-hours with customers out, {n[1]} BAs", file=sys.stderr)

    # DOE-417 events: per-county peak, then sum (rows repeat per county outage episode)
    ev = pd.concat(pd.read_csv(f) for f in events)
    ev["start_time"] = pd.to_datetime(ev["start_time"], utc=True)
    pc = ev.groupby(["event_id", "fips"], as_index=False).agg(
        state=("state_event", "first"), began_local=("Datetime Event Began", "first"),
        restored_local=("Datetime Restoration", "first"), etype=("Event Type", "first"),
        first_out_utc=("start_time", "min"), peak=("max_customers", "max"))
    pc = pc.merge(cw[["fips", "ba", "weight"]], on="fips", how="left")
    pc["peak_ba"] = pc["peak"] * pc["weight"]
    byba = pc.groupby(["event_id", "ba"], as_index=False)["peak_ba"].sum()
    top = byba.sort_values("peak_ba", ascending=False).drop_duplicates("event_id")
    e = pc.groupby("event_id", as_index=False).agg(
        state=("state", "first"), etype=("etype", "first"), began_local=("began_local", "first"),
        restored_local=("restored_local", "first"), first_out_utc=("first_out_utc", "min"),
        counties=("fips", "nunique"))
    e = e.merge(pc.drop_duplicates(["event_id", "fips"]).groupby("event_id")["peak"].sum()
                .rename("peak_customers_upper").reset_index(), on="event_id")
    e = e.merge(top.rename(columns={"ba": "main_ba", "peak_ba": "main_ba_peak"}), on="event_id", how="left")
    e["cause"] = e["etype"].str.lower().map(classify)
    e.to_parquet(OUT / "doe417_events.parquet", index=False)
    print(f"doe417_events: {len(e)} events; by cause: {e['cause'].value_counts().to_dict()}", file=sys.stderr)


def classify(t: str) -> str:
    """Coarse cause: 'supply' = generation/fuel/system-operations (what grid data can see);
    'weather' = wires damage; 'security' = attacks/vandalism; else 'other'."""
    t = str(t)
    if any(k in t for k in ("fuel", "system operation", "load shed", "public appeal", "generation")):
        return "supply"
    if "winter" in t:
        return "winter"          # mixed: Uri/Elliott were generation failures in winter storms
    if any(k in t for k in ("weather", "storm", "hurricane", "wildfire", "fire", "transmission")):
        return "weather"
    if any(k in t for k in ("vandal", "attack", "sabotage", "suspicious", "cyber", "theft")):
        return "security"
    return "other"


if __name__ == "__main__":
    build()
