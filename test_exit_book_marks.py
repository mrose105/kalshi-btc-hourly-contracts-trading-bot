"""Exits must price off resting orders, and must never be blocked by them.

The exit ladder — stop trigger, edge_gone, gamma_lock, every peak and pnl_pct —
derives from the bid/ask set once at the top of manage(). Those came from the
bulk /markets feed, which lags the book.

Measured 2026-09-14 on C-26SEP1413-B78850: the feed quoted yes_ask 0.30
(NO mark 0.70, position -22.2%) while the best resting NO bid was 0.41
(yes_ask 0.59, position -54%). The sell filled at 0.41 against 124 contracts
that had been resting there the whole time. Every exit decision in that window
was made against a price that did not exist.

The danger in the fix is the opposite failure: an exit that cannot price itself
must still be able to exit. So the fail-soft path is pinned as hard as the
happy path.

Run:  python3 test_exit_book_marks.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from kalshi_btc_bot import config as C
from kalshi_btc_bot.portfolio import Portfolio

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('' if cond else ': ' + detail)}")


src = open("kalshi_btc_bot/positions.py").read()

i_get = src.find("bid, ask, close_time, status = self.get_price(ticker)")
i_book = src.find("self.portfolio.book_quote(ticker)")
i_mid = src.find("mid = ((1.0 - ask) if is_no")
i_peak = src.find('self.portfolio.positions[ticker]["peak"]')
i_stop = src.find('reason="misprice_failed')

check("book re-price happens AFTER the feed quote", 0 < i_get < i_book)
check("book re-price happens BEFORE mid/pnl are derived", 0 < i_book < i_mid,
      "a stale mark would still reach the exit ladder")
check("book re-price happens BEFORE the peak is updated", 0 < i_book < i_peak)
check("book re-price happens BEFORE the stop", 0 < i_book < i_stop)
check("only a valid two-sided book overrides the feed",
      "if _bb > 0 and _ba > 0:" in src,
      "an empty book must not zero the mark")
check("the override is gated by config",
      'getattr(_C, "EXIT_VALIDATE_BOOK", True)' in src)
check("config flag exists and defaults on",
      getattr(C, "EXIT_VALIDATE_BOOK", None) is True)

# The fail-soft contract: book_quote returns (0,0) on anything degenerate, and
# the caller must then keep the feed quote rather than skip the position.
class _Stub(Portfolio):
    def __init__(self, book):
        self._book = book
        self._book_quote_cache = {}
    def _orderbook(self, ticker):
        return self._book

for name, book in (("empty", {"yes": [], "no": []}),
                   ("one-sided", {"yes": [[7.0, "80"]], "no": []}),
                   ("crossed", {"yes": [[60.0, "5"]], "no": [[60.0, "5"]]})):
    q = _Stub(book).book_quote("T")
    check(f"{name} book yields (0,0) so the feed quote stands", q == (0.0, 0.0),
          f"got {q}")

good = _Stub({"yes": [[28.0, "50"]], "no": [[59.0, "100"]]}).book_quote("T")
check("a real book yields a usable two-sided quote",
      good[0] == 0.28 and abs(good[1] - 0.41) < 1e-9, f"got {good}")

# THE 2026-09-14 CASE, from the recorded order payload for C-26SEP1413-B78850.
# `no` levels are resting NO BIDS and topped at 41c, so yes_ask = 1 - 0.41 =
# 0.59 and the NO mark (what selling NO fetches) = 1 - 0.59 = 0.41 — exactly
# where the order filled. The feed meanwhile quoted yes_ask 0.30, a NO mark of
# 0.70. An earlier version of this test put the 41c level on the YES side and
# "failed"; the fixture was wrong, not the code.
b = _Stub({"yes": [[30.0, "80"], [28.0, "40"]],
           "no":  [[41.0, "124"], [39.0, "13"]]})
yb, ya = b.book_quote("B78850")
feed_no_mark = 1.0 - 0.30          # what get_price() was reporting
book_no_mark = 1.0 - ya            # what the resting book supported
check("book yes_ask is 1 - best NO bid", abs(ya - 0.59) < 1e-9, f"got {ya}")
check("reproduces the 29c gap that motivated this",
      abs(feed_no_mark - book_no_mark) > 0.25,
      f"feed {feed_no_mark:.2f} vs book {book_no_mark:.2f}")
check("the book mark matches where the order actually filled (0.41)",
      abs(book_no_mark - 0.41) < 0.011, f"got {book_no_mark:.3f}")

print(f"\n{len(PASS)}/{len(PASS) + len(FAIL)} passed")
sys.exit(1 if FAIL else 0)
