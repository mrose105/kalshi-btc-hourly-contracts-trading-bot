"""A stale top candidate must not block the runner-up — and must not loosen a gate.

Observed 2026-09-02 15:51: C-26SEP0216-B77350 was ranked top, failed its
fresh-quote re-validation (ranked on bid $0.17, fresh bid $0.13, ratio
1.31x -> 1.09x), and the scan ended. That repeated on five consecutive cycles.
Nothing else was ever attempted, whether or not another contract qualified.

The risk in fixing it is buying something that should not have been bought, so
this pins that every attempted candidate came through the same gates and still
faces its own fresh-quote check, and that at most one position is opened.

Run:  python3 test_no_fallthrough.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot import config as C

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('' if cond else ': ' + detail)}")


app = open("kalshi_btc_bot/app.py").read()
sig = open("kalshi_btc_bot/signals.py").read()

# ── the fallthrough itself ──────────────────────────────────────────────────
check("candidates are collected, not just the first",
      "_ready.append(_s)" in app,
      "app.py still keeps only the top-ranked candidate")
check("buy is attempted in a loop", "for _cand in _ready[" in app)
check("the loop stops at the first fill", "_fire, _ok = _cand, True" in app
      and "break" in app[app.find("for _cand in _ready"):][:400])
check("attempts are capped", 'getattr(_C, "BOUNDARY_NO_MAX_ATTEMPTS"' in app)
check("the cap is at least 1", "max(1, _cap)" in app)

cap = getattr(C, "BOUNDARY_NO_MAX_ATTEMPTS", None)
check("BOUNDARY_NO_MAX_ATTEMPTS exists", cap is not None)
check("cap is small enough to fit a scan interval",
      cap is not None and 1 <= cap <= 10, f"got {cap}")

# ── no gate was loosened ────────────────────────────────────────────────────
check("every candidate still passes the pending gate",
      "_s, _st = pending_e.gate(_c)" in app and "if _s:" in app)
check("ranking still uses the BID, not the ask",
      "ratio = yes_bid / true_p" in sig,
      "signals.py must price the side we transact at")
check("net-edge gate still applied at signal time",
      "if net_edge < _C.BOUNDARY_NO_MIN_NET_EDGE:" in sig)
check("ratio gate still applied at signal time",
      "if ratio > _C.BOUNDARY_NO_OVERPRICING_MIN:" in sig)

# ── one position per scan, and the wing still pairs to the filled leg ──────
i_loop = app.find("for _cand in _ready[")
i_wing = app.find("if _fire:", i_loop)
i_ok = app.find("if _ok:", i_wing)
check("the wing block sits AFTER the attempt loop", 0 < i_loop < i_wing,
      "the wing was unreachable when nested under the loop's break")
check("the wing is still gated on an actual fill", 0 < i_wing < i_ok)
check("the wing pairs to the candidate that filled",
      'wing_mod.toward_spot(ladder, _fire, spot, regime)' in app)
check("only one NO leg can fill per scan",
      app[i_loop:i_wing].count("portfolio.buy_no") == 1)

print(f"\n{len(PASS)}/{len(PASS) + len(FAIL)} passed")
sys.exit(1 if FAIL else 0)
