"""recordings/parquet/trips.parquet: one row per ENTRY in trades.csv, fully attributed.

The P&L table every "where do we make / lose money" query reads from.

Per entry (a buy row): FIFO-matched exits, fees, Kalshi's OFFICIAL result for
the band, the hold-to-settlement counterfactual, and the market context at entry
(regime, z, momentum, vol, spot, distance to the band, minutes to close).

Why not trust trades.csv `pnl`: paper settlements before 2026-11-15 were booked
on our own post-close spot (2/35 wrong), and `pnl` excludes fees. Everything here
is recomputed: net = proceeds - cost - entry fee - exit fee, and settled legs are
re-resolved on the official result.

Fees: taker fee on every entry; exits that say "(maker)" pay none; settlement
pays none; every other exit is a taker sale.

Strategy labels: BOUNDARY_NO (NO buys tagged BOUNDARY_NO), WING (a YES buy in the
same second as a NO buy), SNIPE (reason 'snipe'), YES_OTHER (older YES logic).

Official results are fetched once per ticker and cached in
recordings/parquet/trade_results.parquet (needs network the first time).
Timestamps in trades.csv are America/New_York local time.

Run:  python3 kdb/build_trips.py
"""
import csv, datetime as dt, json, math, os, sys, time, urllib.error, urllib.request
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

import duckdb, pyarrow as pa, pyarrow.parquet as pq

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from kalshi_btc_bot.fees import taker_fee  # noqa: E402

PQ = os.environ.get("KDB_OUT", os.path.join(ROOT, "recordings", "parquet"))
RES = f"{PQ}/trade_results.parquet"
OUT = f"{PQ}/trips.parquet"
ET = ZoneInfo("America/New_York")
API = "https://api.elections.kalshi.com/trade-api/v2/{}/{}"
MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def close_of(ticker):
    """KXBTC-26NOV2401-B60450 -> 2026-11-24 01:00 America/New_York."""
    s = ticker.split("-")[1]
    return dt.datetime(2000 + int(s[:2]), MONTHS[s[2:5]], int(s[5:7]), int(s[7:9]), tzinfo=ET)


def fetch(ticker):
    for path in ("markets", "historical/markets"):
        for attempt in range(3):
            try:
                with urllib.request.urlopen(API.format(path, ticker), timeout=20) as r:
                    m = json.load(r)["market"]
                v = m.get("expiration_value")
                return {"ticker": ticker, "result": m.get("result") or None,
                        "expiration_value": float(v) if v not in (None, "") else None,
                        "lo": float(m["floor_strike"]) if m.get("floor_strike") is not None else None,
                        "hi": float(m["cap_strike"]) if m.get("cap_strike") is not None else None}
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    break
                time.sleep(1 + attempt)
            except Exception:
                time.sleep(1 + attempt)
    return {"ticker": ticker, "result": None, "expiration_value": None, "lo": None, "hi": None}


def results_for(tickers):
    con = duckdb.connect()
    have = {}
    if os.path.exists(RES):
        have = {r[0]: dict(zip(["ticker", "result", "expiration_value", "lo", "hi"], r))
                for r in con.sql(f"SELECT ticker, result, expiration_value, lo, hi FROM '{RES}'").fetchall()}
    now = dt.datetime.now(ET)
    todo = [t for t in tickers
            if (t not in have or have[t]["result"] not in ("yes", "no"))
            and close_of(t) < now - dt.timedelta(minutes=10)]
    if todo:
        print(f"fetching official results for {len(todo)} tickers ...", flush=True)
        with ThreadPoolExecutor(8) as ex:
            for r in ex.map(fetch, todo):
                have[r["ticker"]] = r
        rows = list(have.values())
        tmp = RES + ".tmp"
        pq.write_table(pa.Table.from_pylist(rows), tmp)
        os.replace(tmp, RES)
    return have


def main():
    rows = list(csv.DictReader(open(os.path.join(ROOT, "trades.csv"))))
    for r in rows:
        r["ts"] = dt.datetime.strptime(r["timestamp"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
        r["count"] = int(r["count"])
        r["price"] = float(r["price"])
    rows.sort(key=lambda r: r["ts"])

    no_buy_secs = {r["ts"] for r in rows if r["action"] == "buy" and r["side"] == "no"}
    res = results_for(sorted({r["ticker"] for r in rows}))

    lots = defaultdict(deque)          # (ticker, side) -> open entries
    trips = []
    for r in rows:
        key = (r["ticker"], r["side"])
        if r["action"] == "buy":
            if r["side"] == "no":
                strat = "BOUNDARY_NO" if r["reason"] == "BOUNDARY_NO" else "NO_OTHER"
            elif r["reason"] == "snipe":
                strat = "SNIPE"
            elif any(abs((r["ts"] - t).total_seconds()) <= 2 for t in no_buy_secs):
                strat = "WING"
            else:
                strat = "YES_OTHER"
            t = {"entry_ts": r["ts"], "ticker": r["ticker"], "event": r["ticker"].rsplit("-", 1)[0],
                 "side": r["side"], "strategy": strat, "mode": r["mode"], "count": r["count"],
                 "entry_px": r["price"], "model_p_yes": float(r["true_prob"]) if r["true_prob"] else None,
                 "entry_fee": taker_fee(r["count"], r["price"]),
                 "open": r["count"], "proceeds": 0.0, "exit_fee": 0.0,
                 "exit_ts": None, "exit_reason": None, "exit_px_sum": 0.0}
            lots[key].append(t)
            trips.append(t)
            continue
        # sell: consume FIFO
        left = r["count"]
        reason = r["reason"]
        maker = "(maker)" in reason or reason.startswith("expired_settled")
        while left > 0 and lots[key]:
            t = lots[key][0]
            n = min(left, t["open"])
            t["open"] -= n
            left -= n
            t["proceeds"] += n * r["price"]
            t["exit_px_sum"] += n * r["price"]
            t["exit_fee"] += 0.0 if maker else taker_fee(n, r["price"])
            t["exit_ts"] = r["ts"]
            t["exit_reason"] = reason.split(" ")[0]
            if t["open"] == 0:
                lots[key].popleft()

    con = duckdb.connect()
    qglob = f"{PQ}/quotes/*/*.parquet"
    have_quotes = bool(con.sql(f"SELECT count(*) FROM glob('{qglob}')").fetchall()[0][0])
    out = []
    for t in trips:
        rr = res.get(t["ticker"], {})
        lo, hi, v, result = rr.get("lo"), rr.get("hi"), rr.get("expiration_value"), rr.get("result")
        closed = t["open"] == 0
        n = t["count"]
        cost = n * t["entry_px"]
        won = None if result not in ("yes", "no") else ((result == "yes") == (t["side"] == "yes"))
        if t["exit_reason"] == "expired_settled" and won is not None:
            # re-resolve on the official result (paper used spot before 11-15)
            t["proceeds"] = n * (1.0 if won else 0.0)
        net = (t["proceeds"] - cost - t["entry_fee"] - t["exit_fee"]) if closed else None
        hold = (n * (1.0 if won else 0.0) - cost - t["entry_fee"]) if won is not None else None
        close = close_of(t["ticker"])
        out.append({
            "entry_ts": t["entry_ts"], "exit_ts": t["exit_ts"], "close_ts": close,
            "date_et": t["entry_ts"].date(), "hour_et": t["entry_ts"].hour,
            "weekday": t["entry_ts"].strftime("%a"),
            "ticker": t["ticker"], "event": t["event"], "side": t["side"],
            "strategy": t["strategy"], "mode": t["mode"], "count": n,
            "entry_px": t["entry_px"], "model_p_yes": t["model_p_yes"],
            "exit_px": (t["exit_px_sum"] / n) if closed else None,
            "exit_reason": t["exit_reason"] if closed else "OPEN",
            "mins_to_close": (close - t["entry_ts"]).total_seconds() / 60,
            "hold_mins": ((t["exit_ts"] - t["entry_ts"]).total_seconds() / 60) if t["exit_ts"] else None,
            "lo": lo, "hi": hi, "width": (round(hi - lo + 0.01)) if lo is not None and hi is not None else None,
            "result": result, "expiration_value": v, "won": won,
            "entry_fee": round(t["entry_fee"], 4), "exit_fee": round(t["exit_fee"], 4),
            "net": round(net, 4) if net is not None else None,
            "hold_net": round(hold, 4) if hold is not None else None,
            "exit_minus_hold": round(net - hold, 4) if net is not None and hold is not None else None,
        })

    con.register("t", pa.Table.from_pylist(out))
    if have_quotes:
        # Entry context, AS-OF (at or before entry, within 30 s) — never a later snapshot.
        sql = f"""
        SELECT t.*, q.spot, q.regime, q.direction, q.z, q.mom, q.accel, q.vol_h, q.vol_ratio,
               CASE WHEN q.spot IS NULL OR t.lo IS NULL THEN NULL
                    WHEN q.spot < t.lo THEN t.lo - q.spot
                    WHEN q.spot > t.hi THEN q.spot - t.hi ELSE 0 END AS dist_to_band,
               CASE WHEN q.spot IS NULL OR t.lo IS NULL THEN NULL
                    WHEN q.spot < t.lo THEN 'band_above_spot'
                    WHEN q.spot > t.hi THEN 'band_below_spot' ELSE 'spot_inside' END AS band_side
        FROM t ASOF LEFT JOIN read_parquet('{qglob}', hive_partitioning=true) q
          ON t.entry_ts >= q.ts AND t.entry_ts - q.ts <= INTERVAL 30 SECOND"""
    else:
        sql = "SELECT * FROM t"
    tmp = OUT + ".tmp"
    con.sql(f"COPY ({sql} ORDER BY entry_ts) TO '{tmp}' (FORMAT parquet)")
    os.replace(tmp, OUT)
    s = con.sql(f"""SELECT count(*), count(net), count(won), count(regime),
                    round(sum(net),2), min(date_et), max(date_et) FROM '{OUT}'""").fetchall()[0]
    print(f"trips={s[0]}  closed={s[1]}  official_result={s[2]}  with_context={s[3]}  "
          f"net=${s[4]}  {s[5]}..{s[6]}  -> {OUT}")


if __name__ == "__main__":
    main()
