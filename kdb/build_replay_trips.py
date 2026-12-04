"""recordings/parquet/replay_trips.parquet: every no_exit_replay.py run's trades, one table.

Each `python3 no_exit_replay.py ... --dump-days .replay_out/NAME.json` also writes
.replay_out/NAME_trips.json (one row per replayed trade). This stacks them all with a
`run` column (= NAME) so runs can be compared side by side in DuckDB, plus the
official result and the hold-to-settle counterfactual (from settlements.parquet).

Run:  python3 kdb/build_replay_trips.py          (re-run after new replays)
Query: kdb/queries/24_replay_compare.sql
"""
import glob, json, os
import duckdb, pyarrow as pa

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PQ = os.environ.get("KDB_OUT", os.path.join(ROOT, "recordings", "parquet"))
OUT = f"{PQ}/replay_trips.parquet"
KEYS = ["day", "net", "reason", "ticker", "entry_t", "entry_px", "entry_fee", "exit_t",
        "exit_px", "count", "z", "regime", "direction", "true_prob", "hours", "vr"]


def main():
    rows = []
    for p in sorted(glob.glob(f"{ROOT}/.replay_out/*_trips.json")):
        run = os.path.basename(p)[: -len("_trips.json")]
        try:
            data = json.load(open(p))
        except Exception as e:
            print(f"skip {run}: {e}")
            continue
        for r in data:
            rows.append({"run": run, **{k: r.get(k) for k in KEYS}})
    con = duckdb.connect()
    con.register("r", pa.Table.from_pylist(rows))
    tmp = OUT + ".tmp"
    con.sql(f"""
      COPY (
        SELECT r.run, r.day::DATE AS day, r.ticker, split_part(r.ticker,'-',1)||'-'||split_part(r.ticker,'-',2) AS event,
               r.entry_t::TIMESTAMPTZ AS entry_ts, r.exit_t::TIMESTAMPTZ AS exit_ts,
               split_part(r.reason, ' ', 1) AS exit_reason, r.reason AS reason_full,
               r.reason LIKE '%(maker)%' AS maker_exit,
               r.count::INT AS count, r.entry_px, r.exit_px, r.entry_fee, r.net,
               r.z, r.regime, r.direction, r.true_prob, r.hours AS hours_left, r.vr,
               s.expiration_value AS settled,
               CAST(regexp_extract(r.ticker, '-B([0-9.]+)$', 1) AS DOUBLE) AS centre
        FROM r LEFT JOIN read_parquet('{PQ}/settlements.parquet') s
          ON s.event = split_part(r.ticker,'-',1)||'-'||split_part(r.ticker,'-',2)
        ORDER BY run, entry_ts) TO '{tmp}' (FORMAT parquet)""")
    os.replace(tmp, OUT)
    print(con.sql(f"SELECT run, count(*) trades, round(sum(net),2) net, min(day), max(day) "
                  f"FROM '{OUT}' GROUP BY run ORDER BY run"))


if __name__ == "__main__":
    main()
