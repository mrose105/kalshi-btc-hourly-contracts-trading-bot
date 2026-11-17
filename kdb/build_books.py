"""recordings/books_*.jsonl.gz -> recordings/parquet/books/date=YYYY-MM-DD/part.parquet

One row per (snapshot, ticker): the RESTING order book the bot fetched, as
opposed to the bulk-feed quote in `universe`. Only tickers the bot looked at
(candidates and held positions) are recorded, so coverage is far thinner than
`universe`.

Kalshi books list BIDS ONLY, per side, in CENTS, sorted ASCENDING by price:
  yes = resting YES bids        -> best YES bid  = last yes level
  no  = resting NO bids         -> best YES ask  = 100 - last no level
So `[:3]` is the WORST three levels, not the best. Sizes arrive as strings and
can be fractional. The full ladders are kept as list columns (px in dollars,
size in contracts); the top of book is also broken out into plain columns.

Idempotent: days already converted are skipped unless --force. The current UTC
day is skipped (still being written) unless --include-today.
"""
import argparse, datetime as dt, glob, os, sys, time
import pyarrow as pa, pyarrow.parquet as pq

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from boundary_no_quote_replay import tolerant_jsonl_gz

SRC = os.path.join(ROOT, "recordings")
OUT = os.environ.get("KDB_OUT", os.path.join(ROOT, "recordings", "parquet")) + "/books"
UTC = dt.timezone.utc
LF = pa.list_(pa.float64())

SCHEMA = pa.schema([
    ("ts", pa.timestamp("ms", tz="UTC")), ("ticker", pa.string()), ("event", pa.string()),
    ("hours_left", pa.float64()), ("spot", pa.float64()), ("held", pa.bool_()),
    ("feed_bid", pa.float32()), ("feed_ask", pa.float32()),       # bulk-feed quote at fetch time
    ("best_bid", pa.float32()), ("best_bid_size", pa.float64()),   # best resting YES bid
    ("best_ask", pa.float32()), ("best_ask_size", pa.float64()),   # 1 - best resting NO bid
    ("yes_levels", pa.int16()), ("no_levels", pa.int16()),
    ("yes_depth", pa.float64()), ("no_depth", pa.float64()),       # total contracts resting
    ("yes_px", LF), ("yes_sz", LF), ("no_px", LF), ("no_sz", LF),  # full ladders, ascending
])

def epoch_ms(s):
    return int(dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)

def side(levels):
    """[[cents, 'size'], ...] -> (prices $, sizes), ascending by price, bad rows dropped."""
    px, sz = [], []
    for lv in levels or []:
        try:
            p, s = float(lv[0]) / 100.0, float(lv[1])
        except (TypeError, ValueError, IndexError):
            continue
        if s > 0:
            px.append(p); sz.append(s)
    order = sorted(range(len(px)), key=px.__getitem__)   # enforce ascending, never assume it
    return [px[i] for i in order], [sz[i] for i in order]

def convert(path, force=False):
    day = os.path.basename(path)[len("books_"):-len(".jsonl.gz")]
    dest = f"{OUT}/date={day}/part.parquet"
    if os.path.exists(dest) and not force:
        return f"{day}  skipped (exists)"
    t0 = time.time()
    c = {f.name: [] for f in SCHEMA}
    seen, dupes, bad = set(), 0, 0
    for r in tolerant_jsonl_gz(path):
        t, tk = r.get("t"), r.get("tk")
        if not t or not tk:
            bad += 1; continue
        if (t, tk) in seen:
            dupes += 1; continue
        seen.add((t, tk))
        try:
            now = epoch_ms(t)
        except ValueError:
            bad += 1; continue
        ypx, ysz = side(r.get("yes")); npx, nsz = side(r.get("no"))
        c["ts"].append(now); c["ticker"].append(tk); c["event"].append(tk.rsplit("-", 1)[0])
        c["hours_left"].append(r.get("h")); c["spot"].append(r.get("spot")); c["held"].append(r.get("held"))
        c["feed_bid"].append(r.get("b")); c["feed_ask"].append(r.get("a"))
        c["best_bid"].append(ypx[-1] if ypx else None); c["best_bid_size"].append(ysz[-1] if ysz else None)
        c["best_ask"].append(round(1.0 - npx[-1], 4) if npx else None)
        c["best_ask_size"].append(nsz[-1] if nsz else None)
        c["yes_levels"].append(len(ypx)); c["no_levels"].append(len(npx))
        c["yes_depth"].append(sum(ysz)); c["no_depth"].append(sum(nsz))
        c["yes_px"].append(ypx); c["yes_sz"].append(ysz); c["no_px"].append(npx); c["no_sz"].append(nsz)
    if not c["ts"]:
        return f"{day}  EMPTY (unreadable)"
    tbl = pa.table({k: pa.array(v, type=SCHEMA.field(k).type) for k, v in c.items()}, schema=SCHEMA)
    tbl = tbl.sort_by([("ticker", "ascending"), ("ts", "ascending")])
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".tmp"
    pq.write_table(tbl, tmp, compression="zstd", row_group_size=500_000)
    os.replace(tmp, dest)
    return (f"{day}  rows={tbl.num_rows:,} tickers={len(set(c['ticker'])):,} dupes_dropped={dupes} "
            f"bad={bad} -> {os.path.getsize(dest)/1e6:.1f} MB  [{time.time()-t0:.0f}s]")

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", help="convert one UTC day, e.g. 2026-11-15")
    ap.add_argument("--force", action="store_true", help="rebuild days that already exist")
    ap.add_argument("--include-today", action="store_true")
    a = ap.parse_args()
    today = dt.datetime.now(UTC).strftime("%Y-%m-%d")
    files = sorted(glob.glob(f"{SRC}/books_*.jsonl.gz"))
    if a.day:
        files = [f for f in files if a.day in f]
    for f in files:
        day = os.path.basename(f)[6:16]
        if day >= today and not a.include_today:
            print(f"{day}  skipped (current UTC day, still recording)")
            continue
        print(convert(f, force=a.force), flush=True)
