#!/bin/sh
# Bring the whole DuckDB/parquet layer up to date with the recordings. Every step is
# incremental (finished UTC days only; existing days skipped), so run it daily.
#   sh kdb/update.sh                 (~1-2 min per new day; settlements need network)
# Then re-run analysis:  python3 kdb/situations.py ; sh kdb/queries/run_all.sh
cd "$(dirname "$0")/.." || exit 1
set -e
echo "== trips (live paper trades)";                    python3 kdb/build_trips.py
echo "== books";                                        python3 kdb/build_books.py
echo "== quotes";                                       python3 kdb/build_quotes.py
echo "== universe";                                     python3 kdb/build_universe.py
# after universe: it reads the event list from the universe parquet, so new days need that first
echo "== settlements (Kalshi official results, network)"; python3 kdb/build_settlements.py
echo "== band snapshots";                               python3 kdb/band_snaps.py
echo "done. latest settled day:"
duckdb -no-agent -c "SELECT max(strptime(regexp_extract(event,'KXBTC-(\d\d\w\w\w\d\d)',1),'%y%b%d'))::DATE AS last_settled_day FROM read_parquet('recordings/parquet/settlements.parquet')"
