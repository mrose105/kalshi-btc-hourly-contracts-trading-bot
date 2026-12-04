"""Wing replay: test "buy the wing only when the NO band is ADJACENT to it".

Population = the wings the live code would buy: every recorded tick where the live
SignalEngine.find_boundary_no() fires, wing.toward_spot() picks the band spot is in
(same code path as app.py). One wing per wing-ticker (first fire), held to
settlement (WING_HOLD_TO_SETTLE). Resolved on Kalshi's OFFICIAL expiration_value
(recordings/parquet/settlements.parquet).

Prices: `book_ask` = recorded order-book best ask AS-OF the tick (<= 10 s old;
the books are what live fills against); `feed_ask` = the universe feed (~25 s stale).
Per-contract P&L = won - ask - taker_fee(1, ask).

Geometry recorded per wing (no look-ahead; all known at the tick):
  gap_bands   full bands between the wing band and the NO band (0 = adjacent)
  pos_in_wing where spot sits in the wing band, 0 = far edge, 1 = edge facing NO
  dist        $ from spot to the near edge of the NO band

Policies compared PAIRED on the same wings: baseline (every wing) vs
adjacent-only (skip wings with gap_bands >= 1). Day-clustered bootstrap of the
daily delta, plus a split-half check. Rows go to
recordings/parquet/wing_replay.parquet for querying (kdb/queries/23_wing_replay.sql).

Run:  python3 kdb/wing_replay.py          (≈ several minutes, 4 processes)
"""
from __future__ import annotations

import datetime as dt
import glob
import os
import random
import sys
from collections import defaultdict
from multiprocessing import Pool
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from kalshi_btc_bot import config as C            # noqa: E402
from kalshi_btc_bot import wing as wing_mod       # noqa: E402
from kalshi_btc_bot.fees import taker_fee         # noqa: E402
from kalshi_btc_bot.model import DistModel        # noqa: E402
from kalshi_btc_bot.signals import SignalEngine   # noqa: E402
from boundary_no_quote_replay import (            # noqa: E402
    join_regimes, normalize_universe, tolerant_jsonl_gz)

PQ = os.environ.get("KDB_OUT", os.path.join(ROOT, "recordings", "parquet"))
OUT = f"{PQ}/wing_replay.parquet"
SEED = 7
ITER = 5000


def one_day(day: str) -> list[dict]:
    up, qp = f"{ROOT}/recordings/universe_{day}.jsonl.gz", f"{ROOT}/recordings/quotes_{day}.jsonl.gz"
    if not Path(qp).exists():
        return []
    C.WING_ENABLED = True
    u = tolerant_jsonl_gz(up); u.sort(key=lambda r: r.get("t", ""))
    q = tolerant_jsonl_gz(qp); q.sort(key=lambda r: r.get("t", ""))
    ticks = join_regimes(u, q, tolerance_secs=5)
    del u, q
    engine = SignalEngine(DistModel(), use_market_posterior=True)
    seen, out = set(), []
    for row in ticks:
        rg = row.get("rg") or {}
        spot, vol, vh = row.get("spot"), rg.get("v"), rg.get("vh")
        if spot is None or not vol or vh is None:
            continue
        regime = {"regime": rg.get("r"), "direction": rg.get("d"), "vol": vol,
                  "zscore": rg.get("z") or 0.0, "mom": rg.get("m") or 0.0, "vol_h": vh}
        try:
            now = dt.datetime.fromisoformat(row["t"])
        except Exception:
            continue
        lad = normalize_universe(row, now)
        if not lad:
            continue
        sig = engine.find_boundary_no(float(spot), float(vol), regime, lad, {},
                                      real_cash=500.0, start_total=500.0)
        if sig is None:
            continue
        w = wing_mod.toward_spot(lad, sig, float(spot), regime)
        if w is None or w["ticker"] in seen:
            continue
        seen.add(w["ticker"])
        spot = float(spot)
        wlo, whi = float(w["low"]), float(w["high"])
        nlo, nhi = float(sig["low"]), float(sig["high"])
        nwidth = round(nhi - nlo + 0.01)
        if nlo > whi:                       # NO band above the wing band
            side, gap = "no_above", round((nlo - whi) / nwidth)
            pos, dist = (spot - wlo) / (whi - wlo), nlo - spot
        else:
            side, gap = "no_below", round((wlo - nhi) / nwidth)
            pos, dist = (whi - spot) / (whi - wlo), spot - nhi
        out.append({"day": day, "t": row["t"], "ticker": w["ticker"],
                    "event": w["ticker"].rsplit("-", 1)[0], "no_ticker": sig["ticker"],
                    "lo": wlo, "hi": whi, "no_lo": nlo, "no_hi": nhi,
                    "wing_width": round(whi - wlo + 0.01), "no_width": nwidth,
                    "spot": spot, "no_side": side, "gap_bands": int(gap),
                    "pos_in_wing": pos, "dist": dist,
                    "feed_ask": float(w["ask"]), "vol_h": float(vh),
                    "regime": rg.get("r"), "z": rg.get("z"), "mom": rg.get("m"),
                    "mins_left": w["hours"] * 60})
    print(f"  {day}: {len(out)} wings", flush=True)
    return out


def paired(rows, skip, days, rng_draws, split):
    """Delta of policy 'skip these wings' vs baseline: removing wing r changes P&L by -pnl."""
    daily = defaultdict(float)
    for r in rows:
        if skip(r):
            daily[r["day"]] -= r["pnl"]
    vals = [daily.get(d, 0.0) for d in days]
    obs = sum(vals)
    boots = sorted(sum(vals[i] for i in draw) for draw in rng_draws)
    lo, hi = boots[int(0.025 * ITER)], boots[int(0.975 * ITER)]
    p = sum(b <= 0 for b in boots) / ITER
    h1 = sum(v for d, v in zip(days, vals) if d < split)
    h2 = sum(v for d, v in zip(days, vals) if d >= split)
    better = sum(v > 1e-9 for v in vals); worse = sum(v < -1e-9 for v in vals)
    return obs, lo, hi, p, h1, h2, better, worse


def main() -> None:
    import duckdb, pyarrow as pa
    days = sorted(Path(p).stem.split("_")[1][:10]
                  for p in glob.glob(f"{ROOT}/recordings/universe_*.jsonl.gz"))
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    days = [d for d in days if d < today]
    with Pool(4) as pool:
        wings = [w for day in pool.map(one_day, days) for w in day]

    con = duckdb.connect()
    con.sql("SET TimeZone='UTC'")
    tbl = pa.Table.from_pylist(wings)
    con.register("w0", tbl)
    # book ask AS-OF the tick, at most 10 s old
    con.sql(f"""
      CREATE TABLE w AS
      SELECT w0.*, b.best_ask AS book_ask, s.expiration_value AS settled
      FROM (SELECT *, t::TIMESTAMPTZ AS ts FROM w0) w0
      ASOF LEFT JOIN (SELECT ticker, ts, best_ask FROM read_parquet('{PQ}/books/*/*.parquet',
                       hive_partitioning=true) WHERE best_ask IS NOT NULL) b
        ON b.ticker = w0.ticker AND w0.ts >= b.ts AND w0.ts - b.ts <= INTERVAL 10 SECOND
      LEFT JOIN read_parquet('{PQ}/settlements.parquet') s ON s.event = w0.event""")
    rows = []
    for r in con.sql("SELECT * FROM w").fetchall():
        rows.append(dict(zip(con.sql("SELECT * FROM w LIMIT 0").columns, r)))
    for r in rows:
        v = r["settled"]
        r["won"] = None if v is None else (1.0 if r["lo"] <= float(v) <= r["hi"] else 0.0)
        for k in ("feed", "book"):
            a = r[f"{k}_ask"]
            r[f"pnl_{k}"] = (None if r["won"] is None or a is None or a <= 0 or a >= 1
                             else r["won"] - a - taker_fee(1, a))
    tmp = OUT + ".tmp"
    out_tbl = pa.Table.from_pylist([{k: v for k, v in r.items() if k != "ts"} for r in rows])
    con.register("o", out_tbl)
    con.sql(f"COPY (SELECT * FROM o ORDER BY t) TO '{tmp}' (FORMAT parquet)")
    os.replace(tmp, OUT)
    print(f"\n{len(rows)} wings -> {OUT}")

    for price in ("book", "feed"):
        rs = [dict(r, pnl=r[f"pnl_{price}"]) for r in rows if r[f"pnl_{price}"] is not None]
        if not rs:
            continue
        dset = sorted({r["day"] for r in rs})
        split = dset[len(dset) // 2]
        rng = random.Random(SEED)
        draws = [[rng.randrange(len(dset)) for _ in dset] for _ in range(ITER)]
        print(f"\n=== priced at {price.upper()} ask: {len(rs)} wings over {len(dset)} days "
              f"({dset[0]}..{dset[-1]}, split {split}); units = $ per 1-contract wing")
        print(f"{'gap_bands':10} {'n':>5} {'ask':>6} {'won':>6} {'net/contract':>13} {'total':>8}")
        for g in sorted({r['gap_bands'] for r in rs}):
            b = [r for r in rs if r["gap_bands"] == g]
            print(f"{g:<10} {len(b):5d} {sum(r[f'{price}_ask'] for r in b)/len(b):6.3f} "
                  f"{sum(r['won'] for r in b)/len(b):6.3f} {sum(r['pnl'] for r in b)/len(b):+13.4f} "
                  f"{sum(r['pnl'] for r in b):+8.2f}")
        base = sum(r["pnl"] for r in rs)
        print(f"baseline (all wings) total {base:+.2f}")
        print(f"{'policy':34} {'skipped':>7} {'delta':>8} {'95% CI':>19} {'p(<=0)':>7} "
              f"{'half1':>7} {'half2':>7} {'days +/-':>9}")
        for name, skip in [
            ("adjacent only (skip gap>=1)", lambda r: r["gap_bands"] >= 1),
            ("skip spot in NO-facing quarter", lambda r: r["pos_in_wing"] >= 0.75),
            ("skip gap>=1 AND NO-facing quarter", lambda r: r["gap_bands"] >= 1 and r["pos_in_wing"] >= 0.75),
        ]:
            obs, lo, hi, p, h1, h2, bt, wr = paired(rs, skip, dset, draws, split)
            print(f"{name:34} {sum(map(skip, rs)):7d} {obs:+8.2f} [{lo:+7.2f},{hi:+7.2f}] {p:7.3f} "
                  f"{h1:+7.2f} {h2:+7.2f} {bt:4d}/{wr:<4d}")
    print("\nThe first policy is the one under test (pre-registered); the other two are context."
          "\nFeed ask is ~25 s stale; book ask is what live fills against (books start 2026-07-28).")


if __name__ == "__main__":
    main()
