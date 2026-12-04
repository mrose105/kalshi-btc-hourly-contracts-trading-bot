"""Band snapshots: every band near spot, priced from the book, with the situation.

One dataset for three questions:
  1. THESIS  - after BTC moves, does YES overshoot/linger (NO underpriced), and on
               which bands, at what timescale?          -> kdb/queries/25_thesis.sql
  2. WING    - at a BOUNDARY_NO fire, which YES band is the best wing: the band spot
               is in (current rule), toward momentum, toward/away from the NO band?
  3. LEARN   - walk-forward model of (won - price) from the situation -> kdb/situations.py

Snapshots are taken at
  * the first tick of every minute            (is_minute)  - unconditional map
  * the first tick each NO ticker fires        (is_fire)    - what the bot would trade
using the live SignalEngine.find_boundary_no and wing.toward_spot. Unlike
kdb/wing_replay.py the 20 s lag filter IS applied: dspot_lag is rebuilt from the
recorded spot path (spot now - spot 20 s ago, as regime.py computes it).

Every RANGE band of the expiring hour within $600 of spot is written, with no
MAX_ASK / spread filter (those are trading rules; we want the whole map). No
look-ahead: every feature is known at the tick. Book prices are ASOF (<=10 s old).
Settlement is NOT baked in - join recordings/parquet/settlements.parquet at query
time, so days whose results arrive later just start counting.

Output: recordings/parquet/band_snaps/day=YYYY-MM-DD/data.parquet (one file per
UTC day). Incremental: existing days are skipped; finished days only.

Run:  python3 kdb/band_snaps.py              (new days only)
      python3 kdb/band_snaps.py --rebuild    (all days, ~1 h with 4 processes)
      python3 kdb/band_snaps.py --day 2026-11-28
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import glob
import math
import os
import sys
from multiprocessing import Pool
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from kalshi_btc_bot import config as C            # noqa: E402
from kalshi_btc_bot import wing as wing_mod       # noqa: E402
from kalshi_btc_bot.contracts import parse_contract  # noqa: E402
from kalshi_btc_bot.model import DistModel        # noqa: E402
from kalshi_btc_bot.signals import SignalEngine   # noqa: E402
from boundary_no_quote_replay import (            # noqa: E402
    join_regimes, normalize_universe, tolerant_jsonl_gz)

PQ = os.environ.get("KDB_OUT", os.path.join(ROOT, "recordings", "parquet"))
OUT = f"{PQ}/band_snaps"
MAX_DIST = 600.0          # $ from spot to band mid
LOOKBACKS = (20, 60, 300, 900)
_INT = ("k_z", "k_mom", "no_pick_k")
_DBL = ("pos_in_band", "true_p", "prior_p", "dspot_lag", "mv20", "mv60", "mv300", "mv900",
        "book_bid", "book_ask", "book_bid_sz", "book_ask_sz")
TYPED = ", ".join([f"{c}::BIGINT AS {c}" for c in _INT] + [f"{c}::DOUBLE AS {c}" for c in _DBL])


def _ep(t: str) -> float:
    return dt.datetime.fromisoformat(t).timestamp()


def band_index(lo: float, hi: float, spot: float) -> int:
    """0 = spot inside; +1 = first band above, -1 = first band below, ..."""
    w = hi - lo
    if lo <= spot < hi:
        return 0
    if lo >= spot:
        return 1 + int((lo - spot) // w)
    return -(1 + int((spot - hi) // w))


def one_day(day: str) -> str:
    up = f"{ROOT}/recordings/universe_{day}.jsonl.gz"
    qp = f"{ROOT}/recordings/quotes_{day}.jsonl.gz"
    if not Path(qp).exists():
        return f"{day}: no quotes"
    C.WING_ENABLED = True
    u = tolerant_jsonl_gz(up); u.sort(key=lambda r: r.get("t", ""))
    q = tolerant_jsonl_gz(qp); q.sort(key=lambda r: r.get("t", ""))
    # spot path from the quotes stream (~2 s), used for moves and the lag filter
    path_t, path_s = [], []
    for r in q:
        try:
            if r.get("spot"):
                path_t.append(_ep(r["t"])); path_s.append(float(r["spot"]))
        except Exception:
            pass
    ticks = join_regimes(u, q, tolerance_secs=5)
    del u, q
    engine = SignalEngine(DistModel(), use_market_posterior=True)

    def spot_ago(now: float, secs: float):
        i = bisect.bisect_right(path_t, now - secs) - 1
        if i < 0 or (now - secs) - path_t[i] > max(10.0, secs * 0.5):
            return None
        return path_s[i]

    def range_ago(now: float, secs: float):
        i0 = bisect.bisect_left(path_t, now - secs)
        i1 = bisect.bisect_right(path_t, now)
        seg = path_s[i0:i1]
        return (min(seg), max(seg)) if seg else (None, None)

    rows, seen_fire, last_min = [], set(), None
    for row in ticks:
        rg = row.get("rg") or {}
        spot, vol, vh = row.get("spot"), rg.get("v"), rg.get("vh")
        if spot is None or not vol or vh is None:
            continue
        spot = float(spot)
        try:
            nowdt = dt.datetime.fromisoformat(row["t"]); now = nowdt.timestamp()
        except Exception:
            continue
        ago = {s: spot_ago(now, s) for s in LOOKBACKS}
        dspot_lag = None if ago[20] is None else spot - ago[20]
        regime = {"regime": rg.get("r"), "direction": rg.get("d"), "vol": vol,
                  "zscore": rg.get("z") or 0.0, "mom": rg.get("m") or 0.0,
                  "vol_h": vh, "dspot_lag": dspot_lag}
        minute = row["t"][:16]
        is_minute = minute != last_min
        lad = normalize_universe(row, nowdt)
        sig = wing = None
        if lad:
            sig = engine.find_boundary_no(spot, float(vol), regime, lad, {},
                                          real_cash=500.0, start_total=500.0)
            if sig is not None:
                wing = wing_mod.toward_spot(lad, sig, spot, regime)
        is_fire = sig is not None and sig["ticker"] not in seen_fire
        if not (is_minute or is_fire):
            continue
        last_min = minute
        if is_fire:
            seen_fire.add(sig["ticker"])
        lo15, hi15 = range_ago(now, 900)
        z = float(rg.get("z") or 0.0); mom = float(rg.get("m") or 0.0)
        snap_id = f"{row['t']}"
        for m in row.get("m") or []:
            lo, hi = m.get("lo"), m.get("hi")
            if lo is None or hi is None:
                continue
            lo, hi = float(lo), float(hi)
            mid_px = (lo + hi) / 2
            if abs(mid_px - spot) > MAX_DIST:
                continue
            try:
                exp = dt.datetime.fromisoformat(str(m["ct"]).replace("Z", "+00:00"))
            except Exception:
                continue
            mins_left = (exp - nowdt).total_seconds() / 60
            if not (0 < mins_left <= 61):
                continue
            ask, bid = float(m.get("a") or 0), float(m.get("b") or 0)
            k = band_index(lo, hi, spot)
            width = round(hi - lo + 0.01)
            # model probability (same posterior the NO signal uses)
            true_p = prior_p = None
            if 0 < bid < ask < 1:
                try:
                    c = {**parse_contract(m["tk"], spot, {"floor_strike": lo, "cap_strike": hi}),
                         "ticker": m["tk"], "ask": ask, "bid": bid,
                         "hours": max(0.01, mins_left / 60)}
                    pi = engine._posterior(c, spot, float(vol), regime)
                    true_p, prior_p = pi.get("true_prob"), pi.get("prior_prob")
                except Exception:
                    pass
            # signed moves: + = spot moved TOWARD this band (for k=0: toward band mid)
            sgn = 1.0 if mid_px > spot else -1.0
            mv = {s: (None if ago[s] is None else sgn * (spot - ago[s])) for s in LOOKBACKS}
            # did spot sit in this band in the last 15 min? (the band it just "left")
            in_15m = lo15 is not None and lo15 < hi and hi15 >= lo
            rows.append({
                "snap": snap_id, "t": row["t"], "day": day, "ticker": m["tk"],
                "event": m["tk"].rsplit("-", 1)[0], "lo": lo, "hi": hi, "width": width,
                "spot": spot, "k": k,
                "k_z": (k * (1 if z > 0 else -1)) if z else None,       # + = continuation side
                "k_mom": (k * (1 if mom > 0 else -1)) if mom else None,
                "dist_edge": (lo - spot) if lo > spot else ((spot - hi) if hi <= spot else 0.0),
                "pos_in_band": (spot - lo) / (hi - lo) if k == 0 else None,
                "mins_left": mins_left, "feed_bid": bid, "feed_ask": ask,
                "vol_feed": float(m.get("v") or 0), "true_p": true_p, "prior_p": prior_p,
                "regime": rg.get("r"), "direction": rg.get("d"), "z": z, "mom": mom,
                "vol_h": float(vh), "dspot_lag": dspot_lag,
                "mv20": mv[20], "mv60": mv[60], "mv300": mv[300], "mv900": mv[900],
                "in_band_15m": bool(in_15m),
                "is_minute": is_minute, "is_fire": is_fire,
                "fire_any": sig is not None,
                "is_no_pick": sig is not None and sig["ticker"] == m["tk"],
                "is_wing_pick": wing is not None and wing["ticker"] == m["tk"],
                "no_pick_k": None if sig is None else band_index(float(sig["low"]), float(sig["high"]), spot),
            })
    if not rows:
        return f"{day}: 0 rows"
    import duckdb, pyarrow as pa
    con = duckdb.connect()
    con.sql("SET TimeZone='UTC'")
    con.register("s0", pa.Table.from_pylist(rows))
    books = glob.glob(f"{PQ}/books/*/*.parquet")
    d0 = dt.date.fromisoformat(day)
    dates = f"'{d0 - dt.timedelta(days=1)}', '{d0}', '{d0 + dt.timedelta(days=1)}'"
    if books:
        sel = f"""SELECT s.*, b.best_bid AS book_bid, b.best_ask AS book_ask,
                         b.best_bid_size AS book_bid_sz, b.best_ask_size AS book_ask_sz
          FROM (SELECT *, t::TIMESTAMPTZ AS ts FROM s0) s
          ASOF LEFT JOIN (SELECT ticker, ts, best_bid, best_ask, best_bid_size, best_ask_size
                          FROM read_parquet('{PQ}/books/*/*.parquet', hive_partitioning=true)
                          WHERE date IN ({dates})) b
            ON b.ticker = s.ticker AND s.ts >= b.ts AND s.ts - b.ts <= INTERVAL 10 SECOND"""
    else:
        sel = """SELECT *, t::TIMESTAMPTZ AS ts, NULL::FLOAT AS book_bid, NULL::FLOAT AS book_ask,
                 NULL::DOUBLE AS book_bid_sz, NULL::DOUBLE AS book_ask_sz FROM s0"""
    odir = f"{OUT}/day={day}"
    os.makedirs(odir, exist_ok=True)
    tmp = f"{odir}/data.parquet.{os.getpid()}.tmp"
    # Explicit types: a day with no fires (or no true_p) would otherwise write
    # all-NULL columns typed NULL, which breaks reading the files together.
    con.sql(f"COPY (SELECT * REPLACE ({TYPED}) FROM ({sel}) ORDER BY ts, ticker) "
            f"TO '{tmp}' (FORMAT parquet)")
    os.replace(tmp, f"{odir}/data.parquet")
    n_fire = len({r['snap'] for r in rows if r['is_fire']})
    return f"{day}: {len(rows)} band rows, {n_fire} fire snapshots"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--day")
    ap.add_argument("--procs", type=int, default=4)
    a = ap.parse_args()
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    days = sorted(Path(p).stem.split("_")[1][:10]
                  for p in glob.glob(f"{ROOT}/recordings/universe_*.jsonl.gz"))
    days = [d for d in days if d < today]
    if a.day:
        days = [a.day]
    elif not a.rebuild:
        days = [d for d in days if not Path(f"{OUT}/day={d}/data.parquet").exists()]
    # Prices come from the books parquet: a day built before its books were converted
    # has no prices and silently counts for nothing. Wait for them (books start 07-28).
    if not a.day:
        waiting = [d for d in days if d >= "2026-07-28" and not glob.glob(f"{PQ}/books/date={d}/*.parquet")]
        if waiting:
            print(f"waiting for books parquet (run kdb/build_books.py): {', '.join(waiting)}")
        days = [d for d in days if d not in waiting]
    print(f"{len(days)} day(s) to build -> {OUT}", flush=True)
    with Pool(a.procs) as pool:
        for msg in pool.imap_unordered(one_day, days):
            print("  " + msg, flush=True)


if __name__ == "__main__":
    main()
