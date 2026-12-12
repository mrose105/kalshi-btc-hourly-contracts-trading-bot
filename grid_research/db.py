"""Build / open the queryable grid database (DuckDB over the parquet store).

    .venv/bin/python3 db.py build          # (re)create data/grid.duckdb
    .venv/bin/python3 db.py sql "SELECT ..."  # run a query, print result
    duckdb data/grid.duckdb                 # or use the duckdb CLI directly

Objects
  balance        VIEW   hourly per BA: demand, demand_fcst, net_gen, interchange, ng_<fuel>
  subregion      VIEW   hourly demand per BA subregion (ba, subba, mw)
  interchange    VIEW   hourly flow BA -> directly interconnected BA (ba, diba, mw; +export)
  features       TABLE  hourly stress features per BA (tight, fcst_miss, import_share, firm_ratio, ...)
  episodes       TABLE  served-below-forecast shortfall episodes (stress.py detector)
  known_events   TABLE  documented load-shed / major outage events
  outage_ba_hour VIEW   EAGLE-I customers out per BA-hour, 2014-2023 (labels.py)
  doe417_events  VIEW   DOE-417 disturbances with main BA and coarse cause (labels.py)
  county_ba      VIEW   county FIPS -> BA crosswalk from EIA-861 (labels.py)
  model_test_scores VIEW out-of-time model scores 2021-2023 (model.py)
  weather        VIEW   daily NOAA GHCN weather per BA, 2015-2023 (weather.py)
Views read parquet in place, so re-running `eia.py bulk` refreshes them without a rebuild;
`features`/`episodes` are materialized and need `db.py build` after new data.
"""
from __future__ import annotations

import sys
from pathlib import Path

import duckdb
import pandas as pd

ROOT = Path(__file__).resolve().parent
STORE = ROOT / "data" / "store"
DB = ROOT / "data" / "grid.duckdb"


def connect(read_only: bool = True) -> duckdb.DuckDBPyConnection:
    return duckdb.connect(str(DB), read_only=read_only)


def build() -> None:
    import stress  # local module; computes features with no look-ahead
    con = duckdb.connect(str(DB))
    con.execute(f"CREATE OR REPLACE VIEW balance AS SELECT * FROM read_parquet('{STORE}/balance.parquet')")
    con.execute(f"CREATE OR REPLACE VIEW subregion AS SELECT * FROM read_parquet('{STORE}/subregion/*.parquet', union_by_name=true)")
    con.execute(f"CREATE OR REPLACE VIEW interchange AS SELECT * FROM read_parquet('{STORE}/interchange/*.parquet', union_by_name=true)")

    lab = STORE / "labels"
    if lab.exists():   # built by labels.py
        con.execute(f"CREATE OR REPLACE VIEW outage_ba_hour AS SELECT * FROM read_parquet('{lab}/outage_ba_hour.parquet')")
        con.execute(f"CREATE OR REPLACE VIEW doe417_events AS SELECT * FROM read_parquet('{lab}/doe417_events.parquet')")
        con.execute(f"CREATE OR REPLACE VIEW county_ba AS SELECT * FROM read_parquet('{lab}/county_ba.parquet')")
    if (STORE / "weather").exists():   # built by weather.py
        con.execute(f"CREATE OR REPLACE VIEW weather AS SELECT * FROM read_parquet('{STORE}/weather/*.parquet')")
    if (STORE / "model_test_scores.parquet").exists():   # built by model.py
        con.execute(f"CREATE OR REPLACE VIEW model_test_scores AS SELECT * FROM read_parquet('{STORE}/model_test_scores.parquet')")

    print("computing features ...", file=sys.stderr)
    f = stress.load()
    keep = ["ba", "utc", "local", "region", "demand", "demand_fcst", "net_gen", "interchange",
            "peak_trail", "ratio", "bias", "fcst_miss", "tight", "import_share", "firm", "firm_ratio"]
    feats = f[[c for c in keep if c in f.columns]]
    con.execute("CREATE OR REPLACE TABLE features AS SELECT * FROM feats")
    ep = stress.detect(f)
    con.execute("CREATE OR REPLACE TABLE episodes AS SELECT * FROM ep")
    ke = pd.DataFrame(stress.KNOWN_EVENTS, columns=["ba", "start_date", "end_date", "description"])
    con.execute("CREATE OR REPLACE TABLE known_events AS SELECT * FROM ke")
    for t in [r[0] for r in con.execute("SELECT table_name FROM information_schema.tables ORDER BY 1").fetchall()]:
        n = con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
        print(f"  {t:13s} {n:>12,} rows", file=sys.stderr)
    con.close()
    print(f"built {DB}", file=sys.stderr)


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in ("build", "sql"):
        sys.exit(__doc__)
    if sys.argv[1] == "build":
        build()
    else:
        with connect() as con:
            print(con.sql(" ".join(sys.argv[2:])))


if __name__ == "__main__":
    main()
