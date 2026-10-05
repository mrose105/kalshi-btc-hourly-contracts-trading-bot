"""Price-distance constants must come from the instrument, not from literals.

Every live-vs-backtest divergence this bot has shipped was an instrument fact
encoded as a constant in code that assumed BTC (RANGE_WIDTH 250-vs-100, the
60s-vs-2.5h momentum window, _roll_session). Ten distance constants were still
bare BTC dollar values in config.py. Ported to SPX unchanged they would be off
by ~12x: BTC's hourly sigma is ~$299, SPX's is ~26 points.

The first test is the one that matters — BTC must be byte-identical, so this
refactor cannot have changed live behaviour.
"""
import sys
sys.path.insert(0, ".")

_FIELDS = {
    "MIN_RANGE_BOUNDARY_BUFFER": "min_range_boundary_buffer",
    "STRIKE_CLUSTER_DIST":       "strike_cluster_dist",
    "MAX_OTM_B":                 "max_otm_b",
    "MAX_OTM_T":                 "max_otm_t",
    "NO_DIST_MIN":               "no_dist_min",
    "NO_DIST_MAX":               "no_dist_max",
    "BOUNDARY_NO_OTM_MIN":       "boundary_no_otm_min",
    "BOUNDARY_NO_OTM_MAX":       "boundary_no_otm_max",
    "TIME_EXIT_NEAR_DIST":       "time_exit_near_dist",
    "BOUNDARY_RISK_DIST":        "boundary_risk_dist",
}

# The literal values that were in config.py before the refactor.
_BTC_BEFORE = {
    "MIN_RANGE_BOUNDARY_BUFFER": 40,  "STRIKE_CLUSTER_DIST": 150,
    "MAX_OTM_B": 150,                 "MAX_OTM_T": 100,
    "NO_DIST_MIN": -300,              "NO_DIST_MAX": 100,
    "BOUNDARY_NO_OTM_MIN": -250,      "BOUNDARY_NO_OTM_MAX": -10,
    "TIME_EXIT_NEAR_DIST": 15,        "BOUNDARY_RISK_DIST": 15,
}


def test_btc_is_byte_identical_to_the_old_literals():
    """THE PARITY TEST. The refactor must not have moved a single BTC value."""
    from kalshi_btc_bot import config as C
    from kalshi_btc_bot.instrument import ACTIVE
    assert ACTIVE.name == "BTC", "default instrument must still be BTC"
    for const, want in _BTC_BEFORE.items():
        assert getattr(C, const) == want, f"{const}: {getattr(C, const)} != {want}"


def test_every_distance_constant_is_sourced_from_the_instrument():
    """No literal may survive in config.py — that is how BTC leaked before."""
    src = open("kalshi_btc_bot/config.py").read()
    for const, field in _FIELDS.items():
        assert f"{const}" in src
        line = [l for l in src.splitlines() if l.startswith(f"{const} ")
                or l.startswith(f"{const}=")]
        assert line, const
        assert f"_INST.{field}" in line[0], (
            f"{const} is still a literal: {line[0]!r}")


def test_spx_defines_all_of_them():
    from kalshi_btc_bot.instrument import BTC, SPX
    for field in _FIELDS.values():
        assert hasattr(SPX, field), f"SPX missing {field}"
        assert hasattr(BTC, field), f"BTC missing {field}"


def test_spx_values_are_not_btc_values():
    """The whole point. A ported literal is the bug this prevents."""
    from kalshi_btc_bot.instrument import BTC, SPX
    for field in _FIELDS.values():
        assert getattr(SPX, field) != getattr(BTC, field), (
            f"{field} is identical on both instruments — almost certainly a "
            f"BTC literal that was never re-derived")


def test_spx_distances_are_scaled_to_spx_sigma():
    """SPX ~= BTC * 0.0857, the ratio of their hourly price sigmas.

    Measured 2026-08-22 on 60d of 5-minute bars: BTC $299.21/hour vs SPX 25.65
    points/hour. Allow generous tolerance for the deliberate rounding.
    """
    from kalshi_btc_bot.instrument import BTC, SPX
    k = 25.65 / 299.21
    for field in _FIELDS.values():
        btc, spx = getattr(BTC, field), getattr(SPX, field)
        expected = btc * k
        # rounding to a half point is a large relative move on small values
        tol = max(0.55, abs(expected) * 0.15)
        assert abs(spx - expected) <= tol, (
            f"{field}: SPX {spx} is not ~{expected:.2f} "
            f"(BTC {btc} x {k:.4f})")


def test_signs_are_preserved():
    """A sign flip would invert a gate — OTM_MIN/MAX and NO_DIST_MIN are < 0."""
    from kalshi_btc_bot.instrument import BTC, SPX
    for field in _FIELDS.values():
        b, s = getattr(BTC, field), getattr(SPX, field)
        assert (b < 0) == (s < 0), f"{field}: sign differs ({b} vs {s})"


def test_otm_bounds_stay_ordered():
    """MIN must be further OTM than MAX, or the window is empty."""
    from kalshi_btc_bot.instrument import BTC, SPX
    for inst in (BTC, SPX):
        assert inst.boundary_no_otm_min < inst.boundary_no_otm_max, inst.name
        assert inst.no_dist_min < inst.no_dist_max, inst.name


def test_spx_profile_still_carries_its_own_vol_cone():
    """Guards against a future edit collapsing SPX back onto BTC's cone."""
    from kalshi_btc_bot.instrument import BTC, SPX
    assert SPX.vol_h_floor < BTC.vol_h_floor
    assert SPX.vol_regime_low_h < BTC.vol_regime_low_h
    assert SPX.market_hours is True and BTC.market_hours is False


# ─────────────────────────────────────────────────────────────────────────────
# NDX, added 2026-10-05. Its failure mode is inheriting another index's cone:
# NDX's p25 realized 1h vol (0.001668) sits ABOVE SPX's p50 (0.001513), so SPX's
# constants would classify a third of ordinary NDX hours as a high-vol regime,
# and BTC's 0.003 floor would clamp vol upward on most NDX observations.
# ─────────────────────────────────────────────────────────────────────────────
def test_ndx_vol_cone_is_its_own():
    from kalshi_btc_bot.instrument import BTC, SPX, NDX
    assert NDX.vol_h_floor not in (BTC.vol_h_floor, SPX.vol_h_floor)
    assert NDX.vol_h_cap not in (BTC.vol_h_cap, SPX.vol_h_cap)
    assert NDX.vol_regime_low_h not in (BTC.vol_regime_low_h, SPX.vol_regime_low_h)
    assert NDX.vol_regime_high_h not in (BTC.vol_regime_high_h, SPX.vol_regime_high_h)


def test_ndx_cone_brackets_its_measured_vol():
    """Measured 4,653 5-min ^NDX bars to 2026-10-05: p1 0.000813, p25 0.001668,
    p50 0.002419, p95 0.005844, max 0.010358."""
    from kalshi_btc_bot.instrument import NDX
    P1, P25, P50, P95, MAX = 0.000813, 0.001668, 0.002419, 0.005844, 0.010358
    assert NDX.vol_h_floor < P1, "floor must sit below the observed p1"
    assert NDX.vol_h_cap > MAX, "cap must leave headroom over the worst hour"
    assert NDX.vol_regime_low_h <= P50, "LOW boundary above the median pins the regime"
    assert NDX.vol_regime_high_h >= P50, "HIGH boundary below the median pins the regime"
    assert P25 * 0.8 <= NDX.vol_regime_low_h <= P25 * 1.2
    assert P95 * 0.8 <= NDX.vol_regime_high_h <= P95 * 1.2


def test_ndx_distances_scale_from_spx_by_measured_sigma():
    """NDX 1h sigma is 6.36x SPX's IN POINTS (75.1 vs 11.8 on one 60-day
    window). Every distance should carry that ratio, within rounding."""
    from kalshi_btc_bot.instrument import SPX, NDX
    RATIO = 75.1 / 11.8
    for f in _FIELDS.values():
        s, n = getattr(SPX, f), getattr(NDX, f)
        if s == 0:
            continue
        got = n / s
        assert 0.85 * RATIO <= got <= 1.15 * RATIO, (
            f"{f}: NDX/SPX = {got:.2f}, expected ~{RATIO:.2f}")


def test_ndx_series_is_the_liquid_one():
    from kalshi_btc_bot.instrument import NDX
    assert NDX.series == ("KXNASDAQ100U",), (
        "KXNASDAQ100U is the hourly above/below book with 296k volume; the bare "
        "NASDAQ100* tickers are legacy and return zero open markets")


def test_ndx_is_market_hours():
    from kalshi_btc_bot.instrument import NDX
    assert NDX.market_hours is True, "NDX is a cash index, not 24/7 like BTC"


def test_ndx_feed_is_distinct_from_spx():
    from kalshi_btc_bot.spx_feed import SPXFeed, NDXFeed
    assert NDXFeed.YF_SYMBOL != SPXFeed.YF_SYMBOL
    assert NDXFeed.BOOTSTRAP_SYMBOL != SPXFeed.BOOTSTRAP_SYMBOL
    assert "NDX" in NDXFeed.BOOTSTRAP_SYMBOL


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