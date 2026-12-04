#!/bin/sh
# Re-run every review query into one text file you can read top to bottom.
#   sh kdb/queries/run_all.sh            -> .replay_out/review_all.txt
# Run from the project root with DuckDB CLI closed (or it's fine open: everything reads parquet).
cd "$(dirname "$0")/../.." || exit 1
OUT=.replay_out/review_all.txt
{
  echo "# review run $(date '+%Y-%m-%d %H:%M %Z')"
  for f in 10_overview 11_where_we_lose 12_context 13_exit_counterfactual 16_entry_calibration \
           17_wings_hold 18_wing_sell_vs_hold 20_no_exit_fairness 21_wing_no_joint \
           22_positioning 23_wing_replay; do
    echo; echo "################ $f ################"
    printf ".maxrows 200\n.read kdb/queries/00_setup.sql\n.read kdb/queries/$f.sql\n" | duckdb -no-agent 2>&1
  done
  echo; echo "################ 25_thesis (band_snaps) ################"
  printf ".maxrows 200\n.read kdb/queries/25_thesis.sql\n" | duckdb -no-agent 2>&1
  for t in eg_bid94 eg_skip100; do
    echo; echo "################ 24_replay_compare  eg_base vs $t ################"
    printf ".maxrows 200\nSET VARIABLE base='eg_base';\nSET VARIABLE treat='$t';\n.read kdb/queries/24_replay_compare.sql\n" \
      | duckdb -no-agent 2>&1
  done
} > "$OUT"
echo "wrote $OUT ($(wc -l < "$OUT") lines)"
