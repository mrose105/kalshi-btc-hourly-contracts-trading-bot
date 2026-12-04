"""recordings/quotes_*.jsonl.gz -> recordings/parquet/quotes/date=YYYY-MM-DD/part.parquet

One row per bot scan (~2s): spot plus the bot's OWN regime reading at that
moment — label, direction, z, momentum, acceleration, vol fields. This is what
RegimeEngine.detect() returned live, so research on "what follows each label"
uses exactly what the bot saw, not a re-implementation.

The `l` field (the filtered candidate ladder) is not copied: `universe` already
holds every band, unfiltered. Only its length is kept, as n_candidates.
`ac` (acceleration) was added to the recorder in August; older rows have it NULL.

Idempotent: days already converted are skipped unless --force. The current UTC
day is skipped (still being written) unless --include-today.
"""
import argparse, datetime as dt, glob, os, sys, time
import pyarrow as pa, pyarrow.parquet as pq

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from boundary_no_quote_replay import tolerant_jsonl_gz

SRC = os.path.join(ROOT, "recordings")
OUT = os.environ.get("KDB_OUT", os.path.join(ROOT, "recordings", "parquet")) + "/quotes"
UTC = dt.timezone.utc

SCHEMA = pa.schema([
    ("ts", pa.timestamp("ms", tz="UTC")), ("spot", pa.float64()),
    ("regime", pa.string()), ("direction", pa.string()),
    ("z", pa.float64()), ("mom", pa.float64()), ("accel", pa.float64()),
    ("vol", pa.float64()), ("vol_h", pa.float64()), ("vol_ratio", pa.float64()),
    ("vol_compressed", pa.bool_()), ("n_candidates", pa.int16()),
])

def epoch_ms(s):
    return int(dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)

def convert(path, force=False):
    day = os.path.basename(path)[len("quotes_"):-len(".jsonl.gz")]
    dest = f"{OUT}/date={day}/part.parquet"
    if os.path.exists(dest) and not force:
        return f"{day}  skipped (exists)"
    t0 = time.time()
    c = {f.name: [] for f in SCHEMA}
    seen, dupes, bad = set(), 0, 0
    for r in tolerant_jsonl_gz(path):
        t, spot, rg = r.get("t"), r.get("spot"), r.get("rg") or {}
        if not t or spot is None or not rg:
            bad += 1; continue
        if t in seen:
            dupes += 1; continue
        seen.add(t)
        try:
            now = epoch_ms(t)
        except ValueError:
            bad += 1; continue
        c["ts"].append(now); c["spot"].append(spot)
        c["regime"].append(rg.get("r")); c["direction"].append(rg.get("d"))
        c["z"].append(rg.get("z")); c["mom"].append(rg.get("m")); c["accel"].append(rg.get("ac"))
        c["vol"].append(rg.get("v")); c["vol_h"].append(rg.get("vh")); c["vol_ratio"].append(rg.get("vr"))
        c["vol_compressed"].append(rg.get("vc")); c["n_candidates"].append(len(r.get("l") or []))
    if not c["ts"]:
        return f"{day}  EMPTY (unreadable)"
    tbl = pa.table({k: pa.array(v, type=SCHEMA.field(k).type) for k, v in c.items()}, schema=SCHEMA)
    tbl = tbl.sort_by([("ts", "ascending")])
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".tmp"
    pq.write_table(tbl, tmp, compression="zstd")
    os.replace(tmp, dest)
    return (f"{day}  rows={tbl.num_rows:,} dupes_dropped={dupes} bad={bad} "
            f"-> {os.path.getsize(dest)/1e6:.1f} MB  [{time.time()-t0:.0f}s]")

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", help="convert one UTC day, e.g. 2026-11-15")
    ap.add_argument("--force", action="store_true", help="rebuild days that already exist")
    ap.add_argument("--include-today", action="store_true")
    a = ap.parse_args()
    today = dt.datetime.now(UTC).strftime("%Y-%m-%d")
    files = sorted(glob.glob(f"{SRC}/quotes_*.jsonl.gz"))
    if a.day:
        files = [f for f in files if a.day in f]
    for f in files:
        day = os.path.basename(f)[7:17]
        if day >= today and not a.include_today:
            print(f"{day}  skipped (current UTC day, still recording)")
            continue
        print(convert(f, force=a.force), flush=True)
