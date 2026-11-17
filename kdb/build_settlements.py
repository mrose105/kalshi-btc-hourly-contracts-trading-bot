"""recordings/parquet/settlements.parquet: Kalshi's OFFICIAL expiration_value per hourly event.

A band settles YES when lo <= expiration_value <= hi, so one value per event
resolves every band in it. Incremental: only events not already stored are
fetched, and only events whose close time has passed. Needs network access.
"""
import datetime as dt, json, os, time, urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
import duckdb, pyarrow as pa, pyarrow.parquet as pq

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PQ = os.environ.get("KDB_OUT", os.path.join(ROOT, "recordings", "parquet"))
OUT = f"{PQ}/settlements.parquet"
API = "https://api.elections.kalshi.com/trade-api/v2/{}/{}"

def fetch(item):
    event, ticker, close_ts = item
    for path in ("markets", "historical/markets"):      # old markets 404 on /markets
        for attempt in range(3):
            try:
                with urllib.request.urlopen(API.format(path, ticker), timeout=20) as r:
                    v = json.load(r)["market"].get("expiration_value")
                return event, close_ts, (float(v) if v not in (None, "") else None)
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    break
                time.sleep(1 + attempt)
            except Exception:
                time.sleep(1 + attempt)
    return event, close_ts, None

con = duckdb.connect()
have = {}
if os.path.exists(OUT):
    have = {e: (e, c, v) for e, c, v in con.sql(f"SELECT event, close_ts, expiration_value FROM '{OUT}'").fetchall()}
todo = con.sql(f"""
    SELECT event, any_value(ticker), max(close_ts)
    FROM read_parquet('{PQ}/universe/*/*.parquet', hive_partitioning=true)
    WHERE close_ts < now() - INTERVAL 10 MINUTE
    GROUP BY event""").fetchall()
todo = [t for t in todo if t[0] not in have]
print(f"{len(have)} events stored, fetching {len(todo)}", flush=True)
rows, missing = list(have.values()), 0
with ThreadPoolExecutor(8) as ex:
    for i, (e, c, v) in enumerate(ex.map(fetch, todo), 1):
        if v is None:
            missing += 1                 # not cached, so it is retried next run
        else:
            rows.append((e, c, v))
        if i % 200 == 0:
            print(f"  {i}/{len(todo)}", flush=True)
tbl = pa.table({"event": [r[0] for r in rows], "close_ts": [r[1] for r in rows],
                "expiration_value": [r[2] for r in rows]})
pq.write_table(tbl, OUT + ".tmp", compression="zstd")
os.replace(OUT + ".tmp", OUT)
print(f"done: {len(rows)} events with official values, {missing} unresolved")
