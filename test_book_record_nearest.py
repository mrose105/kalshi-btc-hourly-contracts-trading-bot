"""Book capture covers the bands nearest spot for the whole hour (recording only).

Before this, `books` held 404 snapshots in the final 2 minutes across 89 days,
all held positions, because the visible ladder drops contracts inside MIN_HOURS.
"""
import re
import sys
sys.path.insert(0, ".")

APP = open("kalshi_btc_bot/app.py").read()
LADDER = open("kalshi_btc_bot/ladder.py").read()


def _book_step_src():
    i = APP.index("def book_step():")
    return APP[i:APP.index("def summary_step", i)]


def test_setting_exists_and_is_a_positive_band_count():
    from kalshi_btc_bot import config as C
    assert isinstance(C.BOOK_RECORD_NEAREST, int) and C.BOOK_RECORD_NEAREST > 0


def test_ladder_keeps_the_raw_recorded_window_including_expiring_hour():
    assert "self._recorded_markets = win_markets + expiring_markets" in LADDER


def test_book_step_samples_nearest_bands_from_raw_window():
    src = _book_step_src()
    assert "_recorded_markets" in src and "BOOK_RECORD_NEAREST" in src
    assert "floor_strike" in src and "cap_strike" in src
    assert re.search(r"sorted\(near,.*\)\[:n_near\]", src)


def test_nearest_bands_never_reach_trading():
    """Recording only: the new rows must feed record_book and nothing else."""
    src = _book_step_src()
    for forbidden in ("portfolio.buy", "portfolio.sell", "buy_no", "signal_e."):
        assert forbidden not in src, forbidden


def test_held_positions_no_longer_hardcode_zero_hours():
    src = _book_step_src()
    assert "quotes[tk] = (bid, ask, 0.0, True)" not in src
    assert "_hours_to(ct)" in src


def test_book_fetches_run_in_parallel_with_held_first():
    from kalshi_btc_bot import config as C
    assert C.BOOK_RECORD_WORKERS >= 2
    src = _book_step_src()
    assert "ThreadPoolExecutor(max_workers=workers)" in src
    assert "sorted(quotes.items(), key=lambda kv: not kv[1][3])" in src   # held first


def test_only_the_book_thread_uses_the_paced_loop():
    """Every other thread keeps _loop's fixed wait; only book is paced."""
    assert APP.count("target=_loop_paced") == 1
    assert "target=_loop_paced, args=(book_step," in APP


def test_selection_logic_picks_nearest_and_skips_expired():
    """Re-run the selection on synthetic markets to check ordering and filters."""
    import datetime as dt
    now = dt.datetime.now(dt.timezone.utc)
    ct_open = (now + dt.timedelta(minutes=1)).isoformat()
    ct_past = (now - dt.timedelta(minutes=1)).isoformat()
    spot = 65000.0
    mk = lambda c, ct: {"ticker": f"X-B{c}", "floor_strike": c - 50, "cap_strike": c + 49.99,
                        "close_time": ct, "yes_bid_dollars": "0.1", "yes_ask_dollars": "0.2"}
    raw = [mk(c, ct_open) for c in (64650, 64850, 64950, 65050, 65150, 65450)]
    raw.append(mk(65000, ct_past))                      # expired: must be skipped
    raw.append({"ticker": "X-T65000", "floor_strike": None, "cap_strike": 65000,
                "close_time": ct_open})                 # not a band: must be skipped

    def _hours_to(ct):
        return (dt.datetime.fromisoformat(ct) - dt.datetime.now(dt.timezone.utc)).total_seconds() / 3600
    near = []
    for m in raw:
        lo, hi, tk = m.get("floor_strike"), m.get("cap_strike"), m.get("ticker")
        h = _hours_to(m.get("close_time") or "")
        if lo is None or hi is None or not tk or h is None or h < 0:
            continue
        near.append((abs((float(lo) + float(hi)) / 2.0 - spot), tk, h, m))
    picked = [tk for _, tk, _, _ in sorted(near, key=lambda x: x[0])[:3]]
    assert set(picked[:2]) == {"X-B64950", "X-B65050"}, picked      # the two adjacent bands
    assert picked[2] in ("X-B64850", "X-B65150"), picked             # then the next ring out
    assert "X-B65000" not in picked and "X-T65000" not in picked


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            t(); print(f"  PASS  {t.__name__}")
        except AssertionError as e:
            failed += 1; print(f"  FAIL  {t.__name__}: {e}")
    print(f"\n{len(tests)-failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
