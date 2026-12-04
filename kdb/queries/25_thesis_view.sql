-- shared view for 25/26: band_snaps + official settlement
CREATE OR REPLACE VIEW snaps AS
SELECT s.*,
       CASE WHEN st.expiration_value IS NULL THEN NULL
            WHEN st.expiration_value >= s.lo AND st.expiration_value <= s.hi THEN 1.0 ELSE 0.0 END AS won,
       (s.book_bid + s.book_ask) / 2 AS mid
FROM read_parquet('recordings/parquet/band_snaps/*/*.parquet', hive_partitioning=true) s
LEFT JOIN read_parquet('recordings/parquet/settlements.parquet') st ON st.event = s.event
WHERE s.book_bid > 0 AND s.book_ask < 1 AND s.book_ask > s.book_bid;

-- day-clustered t for a per-row value v, grouped by whatever the caller groups by
CREATE OR REPLACE MACRO mv_bucket(x) AS
  CASE WHEN x IS NULL THEN '?'
       WHEN x <= -100 THEN 'a: away >100'
       WHEN x <= -30  THEN 'b: away 30-100'
       WHEN x <   30  THEN 'c: flat'
       WHEN x <  100  THEN 'd: toward 30-100'
       ELSE                'e: toward >100' END;

