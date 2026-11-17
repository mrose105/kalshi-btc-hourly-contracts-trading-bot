"""recordings/universe_*.jsonl.gz -> recordings/parquet/universe/date=YYYY-MM-DD/part.parquet

One row per (snapshot, market). Idempotent: days already converted are skipped
unless --force. The current UTC day is skipped (still being written) unless
--include-today. Uses the tolerant reader, so corrupt gzip members are survived.
"""
import argparse, datetime as dt, glob, os, sys, time
import pyarrow as pa, pyarrow.parquet as pq

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from boundary_no_quote_replay import tolerant_jsonl_gz

SRC = os.path.join(ROOT, "recordings")
OUT = os.environ.get("KDB_OUT", os.path.join(ROOT, "recordings", "parquet")) + "/universe"
UTC = dt.timezone.utc

SCHEMA = pa.schema([
    ("ts", pa.timestamp("ms", tz="UTC")), ("ticker", pa.string()), ("event", pa.string()),
    ("close_ts", pa.timestamp("s", tz="UTC")), ("lo", pa.float64()), ("hi", pa.float64()),
    ("bid", pa.float32()), ("ask", pa.float32()), ("volume", pa.float64()), ("spot", pa.float64()),
])

def epoch_ms(s):
    return int(dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)

def convert(path, force=False):
    day = os.path.basename(path)[len("universe_"):-len(".jsonl.gz")]
    dest = f"{OUT}/date={day}/part.parquet"
    if os.path.exists(dest) and not force:
        return f"{day}  skipped (exists)"
    t0 = time.time()
    c = {f.name: [] for f in SCHEMA}
    seen_t, ct_cache, snaps, dupes = set(), {}, 0, 0
    for r in tolerant_jsonl_gz(path):
        t, spot = r.get("t"), r.get("spot")
        if not t or spot is None:
            continue
        if t in seen_t:                      # same snapshot written twice (two sessions)
            dupes += 1
            continue
        seen_t.add(t)
        try:
            now = epoch_ms(t)
        except ValueError:
            continue
        snaps += 1
        for m in r.get("m") or []:
            tk = m.get("tk")
            if not tk:
                continue
            ct = m.get("ct")
            if ct not in ct_cache:
                try:
                    ct_cache[ct] = epoch_ms(ct) // 1000 if ct else None
                except ValueError:
                    ct_cache[ct] = None
            c["ts"].append(now); c["ticker"].append(tk); c["event"].append(tk.rsplit("-", 1)[0])
            c["close_ts"].append(ct_cache[ct]); c["lo"].append(m.get("lo")); c["hi"].append(m.get("hi"))
            c["bid"].append(m.get("b")); c["ask"].append(m.get("a")); c["volume"].append(m.get("v"))
            c["spot"].append(spot)
    if not c["ts"]:
        return f"{day}  EMPTY (unreadable)"
    tbl = pa.table({k: pa.array(v, type=SCHEMA.field(k).type) for k, v in c.items()}, schema=SCHEMA)
    tbl = tbl.sort_by([("ticker", "ascending"), ("ts", "ascending")])
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".tmp"
    pq.write_table(tbl, tmp, compression="zstd", row_group_size=1_000_000)
    os.replace(tmp, dest)                    # never leave a half-written file behind
    mb = os.path.getsize(dest) / 1e6
    return (f"{day}  snapshots={snaps:,} rows={tbl.num_rows:,} dupes_dropped={dupes} "
            f"-> {mb:.1f} MB  [{time.time()-t0:.0f}s]")

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", help="convert one UTC day, e.g. 2026-11-15")
    ap.add_argument("--force", action="store_true", help="rebuild days that already exist")
    ap.add_argument("--include-today", action="store_true")
    a = ap.parse_args()
    today = dt.datetime.now(UTC).strftime("%Y-%m-%d")
    files = sorted(glob.glob(f"{SRC}/universe_*.jsonl.gz"))
    if a.day:
        files = [f for f in files if a.day in f]
    for f in files:
        day = os.path.basename(f)[9:19]
        if day >= today and not a.include_today:
            print(f"{day}  skipped (current UTC day, still recording)")
            continue
        print(convert(f, force=a.force), flush=True)
