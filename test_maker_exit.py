"""Profit exits rest; stops always cross. Neither may strand a position.

Resting an exit is the one change here that can leave a position open after the
ladder decided to close it, so the failure modes are pinned harder than the
happy path:

  - STOPS NEVER REST. stop_35%, stop_65%, misprice_failed, time_forced_no all
    cross, and cancel any resting order first so a stop is not competing with
    our own stale limit.
  - A rested exit has NO TIMEOUT and cannot get stuck: the ladder keeps running
    over the position every tick, so the stop and expiry tiers are still live
    underneath it.
  - A maker fill pays NO taker fee — that is the entire point.
  - The fill test is CONSERVATIVE: filled only when the standing bid reaches our
    price. A real resting order can also be hit without top-of-book printing
    there, so this undercounts. It must never overcount.

Run:  python3 test_maker_exit.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot import config as C
from kalshi_btc_bot.fees import taker_fee
from kalshi_btc_bot.portfolio import Portfolio

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('' if cond else ': ' + detail)}")


pf_src = open("kalshi_btc_bot/portfolio.py").read()
po_src = open("kalshi_btc_bot/positions.py").read()

# ── EVERY exit reason in the codebase, classified ──────────────────────────
# This is the check that matters. The first version of this feature used a
# token BLACKLIST, so resting was the default and any reason it did not name
# leaked onto the maker path. The 40-day replay caught `no_catastrophe 🛑` —
# the -65% floor — resting for -$6.38, and `boundary_risk ⚠️` was the same bug
# waiting to fire. An allowlist makes crossing the default; this test makes
# sure a NEW exit tier is classified deliberately rather than by accident.
import re
import subprocess

reasons = set()
for f in ("kalshi_btc_bot/positions.py", "kalshi_btc_bot/portfolio.py",
          "kalshi_btc_bot/app.py"):
    for m in re.finditer(r'reason=f?"([^"{]*)', open(f).read()):
        tag = m.group(1).strip().split()
        if tag:
            reasons.add(tag[0])

# Exits that LOSE money, or that must be out now, must never rest.
MUST_CROSS = {"no_catastrophe", "boundary_risk", "misprice_failed",
              "time_forced_no", "near_zero", "snipe_stop", "time_exit_OTM",
              "misprice_time"}
for r in sorted(MUST_CROSS & reasons):
    check(f"{r:<18} crosses", r not in C.MAKER_EXIT_REASONS,
          "a losing or must-be-out exit would rest at a limit")
check("stop_<pct> crosses",
      not any(x.startswith("stop") for x in C.MAKER_EXIT_REASONS))
unclassified = reasons - set(C.MAKER_EXIT_REASONS) - MUST_CROSS - {
    "expired_settled", "snipe", ""}
check("every exit reason is classified, or crosses by default",
      all(u not in C.MAKER_EXIT_REASONS for u in unclassified),
      f"unclassified: {sorted(unclassified)}")
check("the allowlist has no reason that does not exist in the code",
      not (set(C.MAKER_EXIT_REASONS) - reasons),
      f"dead entries: {sorted(set(C.MAKER_EXIT_REASONS) - reasons)}")

i_maker = pf_src.find("if may_rest and _C.PAPER_TRADING")
i_allow = pf_src.find("may_rest = bool(_C.MAKER_EXIT_ENABLED")
check("the maker branch is gated on the allowlist", 0 < i_allow < i_maker,
      "a stop could rest instead of crossing")
check("cancel_maker_rest exists", "def cancel_maker_rest" in pf_src)
i_urgent = i_allow
# The cancel lives in sell() itself, not at the call sites: sell() is the only
# place that executes, so a NEW crossing caller cannot forget it.
i_cancel = pf_src.find("self.cancel_maker_rest(ticker)", i_urgent)
check("a crossing exit cancels the resting order inside sell()",
      0 < i_cancel < i_maker, "a stop would compete with our own stale limit")
check("the cancel happens before any fill path",
      0 < i_cancel < pf_src.find("if _C.PAPER_TRADING:", i_maker))

# ── no timeout, and the ladder still runs underneath ───────────────────────
check("a rested exit has no timeout that crosses",
      "MAKER_EXIT_TIMEOUT" not in pf_src and "MAKER_EXIT_TIMEOUT" not in C.__dict__,
      "a timeout would reintroduce the taker fee this avoids")
i_fill = po_src.find("try_maker_fill(ticker)")
i_price = po_src.find("bid, ask, close_time, status = self.get_price(ticker)")
check("the fill is attempted BEFORE the ladder re-prices", 0 < i_fill < i_price)
check("a failed fill does not skip the ladder",
      "if self.portfolio.try_maker_fill(ticker):" in po_src,
      "only a SUCCESSFUL fill may continue past the tiers")

# ── a maker fill pays no taker fee ─────────────────────────────────────────
i_tmf = pf_src.find("def try_maker_fill")
i_end = pf_src.find("def cancel_maker_rest")
body = pf_src[i_tmf:i_end]
check("try_maker_fill charges NO taker fee", "taker_fee" not in body,
      "a maker fill that pays the taker fee defeats the change")
check("it credits cash at the resting price", "self.real_cash += px * count" in body)
# A maker fill CLOSED a position, so it must reach the TRADE LOG panel like every
# other exit. log_event goes to RECENT EVENTS, a short rolling buffer, so logging
# the fill as an event made it vanish from where exits are read while its buy
# stayed visible. Caught on the first real live maker exit, 2026-09-28.
check("a maker fill logs to TRADE LOG, not RECENT EVENTS",
      "live_view.log_trade(" in body,
      "the completed exit would not appear in the trade panel")
check("it still writes the CSV row", 'self._log_trade("sell"' in body)
# The REST itself is not a trade and correctly stays an event.
# Bounded by the NEXT branch, not by a byte count: a fixed window (this was
# 900 chars) measures how long the comments are, and broke the moment the
# MAKER_EXIT_FLOOR_GAIN rationale was added while the invariant still held.
i_rest = pf_src.find("if may_rest and _C.PAPER_TRADING")
i_cross = pf_src.find("if _C.PAPER_TRADING:", i_rest)
rest_block = pf_src[i_rest:i_cross]
check("the resting branch was located", 0 < i_rest < i_cross,
      f"i_rest={i_rest} i_cross={i_cross}")
check("the resting notice stays an event",
      "log_event" in rest_block and "log_trade" not in rest_block,
      "resting has not sold anything yet")
check("it retires the cost basis", "self.real_port" in body)

# ── behavioural: the conservative fill rule ────────────────────────────────
class _Stub(Portfolio):
    def __init__(self, book, pos):
        self._book = book
        self._book_quote_cache = {}
        self.positions = pos
        self.real_cash = 100.0
        self.real_port = 5.0
        self.realized_pnl = 0.0
        self.trades = 0
        self.log = []
        self.stop_cooldowns = {}
        self.peak_total = 0.0
        import threading
        self.lock = threading.RLock()

    def _orderbook(self, ticker):
        return self._book

    def _log_trade(self, *a, **k):
        self.log.append((a, k))


def mk(book, rest_px, entry=0.80, count=10):
    pos = {"T": {"count": count, "entry": entry, "cost": entry * count,
                 "is_no": True, "peak_bid": entry,
                 "maker_rest": {"price": rest_px, "reason": "edge_gone",
                                "since": 0.0}}}
    return _Stub(book, pos)


# best NO bid 0.85 vs our 0.86 limit -> must NOT fill
s = mk({"no": [[85.0, "200"]], "yes": []}, 0.86)
check("does not fill when the bid is below our limit",
      s.try_maker_fill("T") is False and "T" in s.positions)

# best NO bid 0.86 vs our 0.86 -> fills at OUR price
s = mk({"no": [[86.0, "200"]], "yes": []}, 0.86)
ok = s.try_maker_fill("T")
check("fills when the bid reaches our limit", ok is True and "T" not in s.positions)
check("credits the RESTING price, not the bid", abs(s.real_cash - (100.0 + 0.86 * 10)) < 1e-9,
      f"cash {s.real_cash}")
check("pays no taker fee",
      abs(s.real_cash - (100.0 + 0.86 * 10)) < 1e-9,
      f"a taker fill would be {100.0 + 0.86*10 - taker_fee(10, 0.86)}")
check("books the P&L", abs(s.realized_pnl - (0.86 - 0.80) * 10) < 1e-9)

# a better bid still fills at our limit, never above it
s = mk({"no": [[92.0, "200"]], "yes": []}, 0.86)
s.try_maker_fill("T")
check("never fills better than the resting price",
      abs(s.real_cash - (100.0 + 0.86 * 10)) < 1e-9, f"cash {s.real_cash}")

# degenerate books
for name, book in (("empty", {"no": [], "yes": []}),
                   ("wrong side only", {"no": [], "yes": [[90.0, "10"]]})):
    s = mk(book, 0.86)
    check(f"{name} book does not fill", s.try_maker_fill("T") is False)

# no resting order -> no-op
s = mk({"no": [[99.0, "200"]], "yes": []}, 0.86)
s.positions["T"].pop("maker_rest")
check("no-op when nothing is resting", s.try_maker_fill("T") is False)

# cancel clears it
s = mk({"no": [[99.0, "200"]], "yes": []}, 0.86)
s.cancel_maker_rest("T")
check("cancel_maker_rest removes the order",
      "maker_rest" not in s.positions["T"])

# ── end to end through sell(): profit rests, stop crosses ──────────────────
# These are the two cases that matter live. The source checks above can pass
# while the wiring is wrong, so drive the real sell().
from kalshi_btc_bot import recorder

recorder.record_order = lambda *a, **k: None
C.PAPER_TRADING = True
C.CHARGE_FEES = True
C.MAKER_EXIT_ENABLED = True


def sellable(book, count=10, entry=0.80, rest=None):
    pos = {"count": count, "entry": entry, "cost": entry * count,
           "is_no": True, "peak": entry, "peak_bid": entry}
    if rest is not None:
        pos["maker_rest"] = {"price": rest, "reason": "edge_gone", "since": 0.0}
    s = _Stub(book, {"T": pos})
    s._fresh_quote = lambda t, attempts=1: (0.0, 0.0)
    return s


# A PROFIT exit rests: no fill, no fee, position still open, order recorded.
# Pinned to the at-the-bid rule: the floor has its own section below, and the
# shipped value is a trial setting this check must not depend on.
_floor_shipped = getattr(C, "MAKER_EXIT_FLOOR_GAIN", 0.0)
C.MAKER_EXIT_FLOOR_GAIN = 0.0
s = sellable({"no": [[86.0, "200"]], "yes": []})
out = s.sell("T", 0.86, reason="edge_gone")
check("a profit exit rests instead of selling", out is False and "T" in s.positions)
check("resting books no cash and no fee", abs(s.real_cash - 100.0) < 1e-9)
check("resting records the limit price",
      abs(s.positions["T"]["maker_rest"]["price"] - 0.87) < 1e-9,
      str(s.positions.get("T", {}).get("maker_rest")))

# A STOP on the same position crosses and clears the stale rest.
s = sellable({"no": [[86.0, "200"]], "yes": []}, rest=0.90)
out = s.sell("T", 0.86, reason="stop_35%")
check("a stop crosses even with an order resting", out is True and "T" not in s.positions)
expected = 100.0 + 0.86 * 10 - taker_fee(10, 0.86)
check("a stop pays the taker fee", abs(s.real_cash - expected) < 1e-9,
      f"cash {s.real_cash} vs {expected}")

# THE REGRESSION. no_catastrophe is the -65% floor and matches none of the old
# blacklist tokens, so it rested for -$6.38 in the 08-12..09-26 replay.
s = sellable({"no": [[86.0, "200"]], "yes": []}, rest=0.90)
out = s.sell("T", 0.86, reason="no_catastrophe 🛑")
check("no_catastrophe crosses and clears the rest",
      out is True and "T" not in s.positions,
      "the -65% floor rested at a limit — this is the replay bug")
# boundary_risk only ever fires underwater; same class, never fired in-window.
s = sellable({"no": [[86.0, "200"]], "yes": []}, rest=0.90)
check("boundary_risk crosses",
      s.sell("T", 0.86, reason="boundary_risk ⚠️") is True and "T" not in s.positions)

# Killing the flag restores today's behaviour exactly.
C.MAKER_EXIT_ENABLED = False
s = sellable({"no": [[86.0, "200"]], "yes": []})
out = s.sell("T", 0.86, reason="edge_gone")
check("MAKER_EXIT_ENABLED=False crosses profit exits as before",
      out is True and abs(s.real_cash - expected) < 1e-9)
C.MAKER_EXIT_ENABLED = True

check("MAKER_EXIT_ENABLED exists", isinstance(getattr(C, "MAKER_EXIT_ENABLED", None), bool))
check("MAKER_EXIT_TICKS_INSIDE is a small positive tick count",
      0 < getattr(C, "MAKER_EXIT_TICKS_INSIDE", 0) <= 5)

# ── MAKER_EXIT_FLOOR_GAIN: move the exit PRICE, not the TRIGGER ─────────────
# edge_gone fires on `no_pnl_pct > 0`, which a NO decaying toward $1.00 crosses
# within a tick or two, so realized exits are +2-4%. Making the TIER WAIT
# (NO_EDGE_GONE_MIN_GAIN) measured ~10x worse at 0.20/0.25 because nothing is
# resting during the ride and the position falls through to time_forced_no,
# crossing a thin buzzer book. This raises the resting price instead, so an
# order is on the book the whole way up.
# Shipped inert at 0.0 until measured; set to 0.15 as a PAPER trial on
# 2026-10-16 after the official-settlement re-run (CONFIG_RATIONALE). The guard
# is now a range, not a value: anything past 0.25 is in the regime where maker
# share collapses and was never measured.
check("MAKER_EXIT_FLOOR_GAIN is within the measured range",
      0.0 <= _floor_shipped <= 0.25,
      f"got {_floor_shipped}")

# Off: exactly one tick inside the bid, i.e. today's behaviour.
C.MAKER_EXIT_FLOOR_GAIN = 0.0
s = sellable({"no": [[86.0, "200"]], "yes": []}, entry=0.80)
s.sell("T", 0.86, reason="edge_gone")
check("floor 0.0 rests one tick inside the bid, as before",
      abs(s.positions["T"]["maker_rest"]["price"] - 0.87) < 1e-9,
      str(s.positions["T"]["maker_rest"]))

# On: the floor lifts the rest above the bid. entry 0.80 x 1.15 = 0.92 > 0.87.
C.MAKER_EXIT_FLOOR_GAIN = 0.15
s = sellable({"no": [[86.0, "200"]], "yes": []}, entry=0.80)
out = s.sell("T", 0.86, reason="edge_gone")
check("the floor lifts the rest above the bid",
      out is False and abs(s.positions["T"]["maker_rest"]["price"] - 0.92) < 1e-9,
      str(s.positions.get("T", {}).get("maker_rest")))
check("lifting the rest still books no cash and no fee",
      abs(s.real_cash - 100.0) < 1e-9)

# The floor is a FLOOR, never a ceiling: a bid already past it must not be
# dragged back down, or a position that ran to 0.97 would rest at 0.92.
s = sellable({"no": [[96.0, "200"]], "yes": []}, entry=0.80)
s.sell("T", 0.96, reason="edge_gone")
check("a bid already above the floor is not dragged down to it",
      abs(s.positions["T"]["maker_rest"]["price"] - 0.97) < 1e-9,
      str(s.positions["T"]["maker_rest"]))

# THE CAP. 0.84 x 1.20 = 1.008, and the `0.0 < rest_px < 1.0` guard would
# reject that and silently fall through to CROSSING — losing the free exit on
# exactly the high-cost entries that most need it. Must clamp to 0.99 instead.
C.MAKER_EXIT_FLOOR_GAIN = 0.20
s = sellable({"no": [[86.0, "200"]], "yes": []}, entry=0.84)
out = s.sell("T", 0.86, reason="edge_gone")
check("a floor over $1.00 clamps to $0.99 instead of crossing",
      out is False and "T" in s.positions
      and abs(s.positions["T"]["maker_rest"]["price"] - 0.99) < 1e-9,
      f"out={out} rest={s.positions.get('T', {}).get('maker_rest')}")

# A STOP must still cross, whatever the floor says. The floor only ever applies
# on the allowlisted profit path, but this is the invariant worth re-asserting:
# a floor that leaked onto a stop would leave the position live while underwater.
s = sellable({"no": [[86.0, "200"]], "yes": []}, entry=0.80)
check("the floor never applies to a stop",
      s.sell("T", 0.86, reason="stop_35%") is True and "T" not in s.positions)
s = sellable({"no": [[86.0, "200"]], "yes": []}, entry=0.80)
check("the floor never applies to no_catastrophe",
      s.sell("T", 0.86, reason="no_catastrophe 🛑") is True
      and "T" not in s.positions)
C.MAKER_EXIT_FLOOR_GAIN = 0.0

print(f"\n{len(PASS)}/{len(PASS) + len(FAIL)} passed")
sys.exit(1 if FAIL else 0)
