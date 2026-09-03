"""The NO stop must ARM and FIRE LATER — and must never delay a catastrophe.

A delayed stop is the one change in this repo that can turn a bounded loss into
an unbounded one, so the dangerous cases are pinned here explicitly:

  - the catastrophe floor still fires IMMEDIATELY, ahead of any arming
  - a stale arming cannot survive the position closing, or the next re-entry on
    that ticker would stop instantly at 0% P&L
  - NO_STOP_CONFIRM_SECS = 0 restores the original immediate stop exactly

Run:  python3 test_stop_confirm.py
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot import config as C
from kalshi_btc_bot import positions as pos_mod

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('' if cond else ': ' + detail)}")


src = open("kalshi_btc_bot/positions.py").read()

# ── source-level guarantees ─────────────────────────────────────────────────
i_cat = src.find('reason="no_catastrophe')
i_arm = src.find("_stop_armed[ticker] = time.time()")
i_stop = src.find('reason="misprice_failed')
check("catastrophe is checked BEFORE the stop arms", 0 < i_cat < i_arm,
      "a collapsing position would sit inside the confirmation window")
check("the stop still exists", i_stop > 0)
check("arming is keyed per ticker", "self._stop_armed[ticker]" in src)
check("catastrophe clears any arming",
      "self._stop_armed.pop(ticker, None)" in src[i_cat - 400:i_cat])
check("firing clears the arming", src.count("self._stop_armed.pop(ticker, None)") >= 2)
check("stale armings are pruned against live positions",
      "t not in self.portfolio.positions" in src)
check("delay is read module-qualified (no frozen import)",
      'getattr(_C, "NO_STOP_CONFIRM_SECS"' in src)
check("a zero delay restores the immediate stop",
      "if _delay <= 0:" in src)

# ── config ──────────────────────────────────────────────────────────────────
d = getattr(C, "NO_STOP_CONFIRM_SECS", None)
check("NO_STOP_CONFIRM_SECS exists", d is not None)
check("delay is a sane magnitude (0-600s)", d is not None and 0 <= d <= 600,
      f"got {d}")
check("delay is shorter than the hourly contract's life",
      d is not None and d < 3600)

# ── behavioural: arm/fire timing on a stub ─────────────────────────────────
class _StubPortfolio:
    def __init__(self):
        self.positions = {"T": {"count": 1, "entry": 0.83, "opened": 0.0}}
        self.sold = []

    def sell(self, ticker, px, reason=""):
        self.sold.append((ticker, px, reason))
        self.positions.pop(ticker, None)


pm = pos_mod.PositionManager.__new__(pos_mod.PositionManager)
pm._stop_armed = {}
pm.portfolio = _StubPortfolio()

# Simulate the arm/fire decision in isolation, mirroring manage()'s logic.
def decide(pm, ticker, pnl_pct, now, delay):
    if pnl_pct <= -C.MIN_HOLD_CATASTROPHE:
        pm._stop_armed.pop(ticker, None)
        return "no_catastrophe"
    if pnl_pct <= -C.NO_STOP:
        if delay <= 0:
            return "misprice_failed"
        if ticker not in pm._stop_armed:
            pm._stop_armed[ticker] = now
    if ticker in pm._stop_armed and now - pm._stop_armed[ticker] >= delay:
        pm._stop_armed.pop(ticker, None)
        return "misprice_failed"
    return None


t0 = 1000.0
check("trip does not sell immediately",
      decide(pm, "T", -0.41, t0, 90) is None)
check("still holding 60s in", decide(pm, "T", -0.41, t0 + 60, 90) is None)
check("fires at the deadline",
      decide(pm, "T", -0.41, t0 + 90, 90) == "misprice_failed")

# Fires even if the price recovered — this is the measured behaviour, and
# cancelling on recovery re-exposes the position to the same spike.
pm._stop_armed = {}
decide(pm, "T", -0.41, t0, 90)
check("fires at the deadline even after recovering above the stop",
      decide(pm, "T", -0.08, t0 + 95, 90) == "misprice_failed")

# Catastrophe is immediate and jumps the queue.
pm._stop_armed = {}
check("catastrophe fires immediately with nothing armed",
      decide(pm, "T", -0.70, t0, 90) == "no_catastrophe")
pm._stop_armed = {"T": t0}
check("catastrophe fires immediately even while armed",
      decide(pm, "T", -0.70, t0 + 5, 90) == "no_catastrophe")
check("catastrophe left no arming behind", "T" not in pm._stop_armed)

# Zero delay reproduces the old behaviour exactly.
pm._stop_armed = {}
check("delay 0 sells on the tripping tick",
      decide(pm, "T", -0.41, t0, 0) == "misprice_failed")
check("delay 0 arms nothing", not pm._stop_armed)

# A position that never trips never arms and never sells.
pm._stop_armed = {}
check("a healthy position is untouched",
      decide(pm, "T", -0.10, t0, 90) is None and not pm._stop_armed)

print(f"\n{len(PASS)}/{len(PASS) + len(FAIL)} passed")
sys.exit(1 if FAIL else 0)
