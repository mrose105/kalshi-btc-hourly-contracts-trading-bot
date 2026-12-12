"""WING_MAX_VOL_H: skip the wing when hourly vol is above the ceiling.

Off (None) must be byte-for-byte the old behaviour. On, it declines above the
ceiling, allows at/below it, and treats a missing vol_h as too high (declining
the wing is always safe; buying it blind is not). See
docs/CONFIG_RATIONALE.md#wing_max_vol_h.

Run:  python3 test_wing_vol_filter.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot import config as C
from kalshi_btc_bot import wing as wing_mod

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('' if cond else ': ' + detail)}")


ladder = [
    {"ticker": "B61250", "low": 61200.0, "high": 61300.0, "ask": 0.27},
    {"ticker": "B61350", "low": 61300.0, "high": 61400.0, "ask": 0.20},
]
no_leg = {"ticker": "B61350"}
spot = 61250.0
rg = lambda vh: {"regime": "RANGING", "direction": "NEUTRAL", "vol_h": vh}

check("default is off", getattr(C, "WING_MAX_VOL_H", "missing") is None)

_orig_en, _orig_max = C.WING_ENABLED, C.WING_MAX_VOL_H
try:
    C.WING_ENABLED = True

    C.WING_MAX_VOL_H = None
    w = wing_mod.toward_spot(ladder, no_leg, spot, rg(0.009))
    check("off: high vol still buys the occupied band",
          w is not None and w["ticker"] == "B61250", f"got {w and w['ticker']}")
    w = wing_mod.toward_spot(ladder, no_leg, spot, {"regime": "RANGING"})
    check("off: missing vol_h still buys", w is not None)
    w = wing_mod.toward_spot(ladder, no_leg, spot, None)
    check("off: no regime dict still buys", w is not None)

    C.WING_MAX_VOL_H = 0.0035
    check("on: above the ceiling declines",
          wing_mod.toward_spot(ladder, no_leg, spot, rg(0.0048)) is None)
    w = wing_mod.toward_spot(ladder, no_leg, spot, rg(0.0035))
    check("on: exactly at the ceiling buys", w is not None and w["ticker"] == "B61250")
    w = wing_mod.toward_spot(ladder, no_leg, spot, rg(0.0021))
    check("on: below the ceiling buys", w is not None and w["ticker"] == "B61250")
    check("on: missing vol_h declines",
          wing_mod.toward_spot(ladder, no_leg, spot, {"regime": "RANGING"}) is None)
    check("on: no regime dict declines",
          wing_mod.toward_spot(ladder, no_leg, spot, None) is None)

    C.WING_ENABLED = False
    check("disabled still wins over the filter",
          wing_mod.toward_spot(ladder, no_leg, spot, rg(0.001)) is None)
finally:
    C.WING_ENABLED, C.WING_MAX_VOL_H = _orig_en, _orig_max

print(f"\n{len(PASS)}/{len(PASS) + len(FAIL)} passed")
sys.exit(1 if FAIL else 0)
