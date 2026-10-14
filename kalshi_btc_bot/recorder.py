"""Market-data recorder — captures what the bot actually saw, so the backtest
can eventually replay against a real book instead of pricing off its own model.

Enable with KALSHI_RECORD=1. Writes gzipped JSONL under recordings/, one file
per stream per UTC day.

Three streams, in ascending order of importance to the problem they exist to
solve:

  quotes  one line per scan tick — spot, regime, and the whole visible ladder.
          Reconstructs the entry-side decision set.

  marks   one line per position-management cycle — the live bid/ask on every
          open position. THIS is the stream that fixes exit pricing. The
          backtest currently derives its exit bid from DistModel.true_prob,
          so a simulated exit books a profit that depends on the model being
          right — the exact thing the backtest is meant to be testing. Replaying
          against recorded marks removes that circularity.

  orders  one line per buy/sell attempt — full order-book depth at the moment
          of the decision, the limit sent, and what actually filled. Lets
          realized slippage be measured against top-of-book rather than assumed,
          and lets the adverse-selection haircut in the backtest be calibrated
          from data instead of guessed.

Writing happens on a background thread behind a bounded queue. The trading
threads only ever do a non-blocking put, so recording cannot slow an entry or —
more importantly — delay an exit. If the queue fills (disk stall), records are
dropped and counted rather than blocking the bot.
"""
import atexit
import datetime
import gzip
import json
import os
import queue
import threading
from pathlib import Path

ENABLED = os.getenv("KALSHI_RECORD") == "1"

# NAMESPACED BY INSTRUMENT, with BTC deliberately unchanged.
#
# Running a second instance on another instrument would otherwise interleave its
# contracts into the SAME universe_<day>.jsonl.gz as BTC, silently corrupting
# every replay and every measurement built on them. BTC keeps the bare
# recordings/ path byte-for-byte so the 452MB of existing history, and every
# tool that globs it, keeps working untouched. Anything else gets a subdirectory.
from .instrument import ACTIVE as _REC_INST

_DIR = Path(__file__).parent.parent / "recordings"
if _REC_INST.name != "BTC":
    _DIR = _DIR / _REC_INST.name

# ── ONE RECORDER PER INSTRUMENT, ENFORCED ───────────────────────────────────
# Namespacing above stops BTC and SPX colliding. It does NOT stop two instances
# of the SAME instrument, and that is what actually destroyed data: a second SPX
# process co-wrote recordings/SPX/universe_<day>.jsonl.gz with the user's for
# three days. gzip has no record framing — two appenders interleave members and
# flush mid-stream, so the file stays openable and most of it decompresses, then
# the middle is garbage. SPX lost 3 of 4 days (118/31/117 rows against ~17,000)
# and nothing failed loudly; the damage only surfaced at read time, three days
# later, as a reader crash.
#
# fcntl.flock, not a pidfile. A pidfile has to decide whether a recorded PID is
# stale, which needs a liveness check that can be wrong in both directions — and
# guessing "stale" on a live process is exactly the corruption we are preventing.
# An flock is held by the kernel for as long as the process lives and is released
# on exit, kill -9, or crash, so there is no stale state to adjudicate: if the
# lock is taken, another recorder is genuinely alive right now.
#
# Acquired at IMPORT, and fatal. Later, from _emit(), the exception would surface
# on whichever trading thread happened to record first, possibly mid-order; here
# it lands before the bot has looked at a book. Fatal rather than
# record-disabled because two instances on one instrument are also two instances
# trading one Kalshi account.
_lockfile = None


def _claim_dir() -> None:
    global _lockfile
    import fcntl
    _DIR.mkdir(parents=True, exist_ok=True)
    path = _DIR / ".recorder.lock"
    f = open(path, "w")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise SystemExit(
            f"\n  ✖  Another {_REC_INST.name} recorder already holds "
            f"{path}.\n"
            f"     Two processes appending the same .jsonl.gz silently corrupt\n"
            f"     it — this is what destroyed three days of SPX data.\n\n"
            f"     Either that instance is still running (check {_DIR}/ mtimes\n"
            f"     — do NOT use ps, the sandbox reports every process dead), or\n"
            f"     stop it before starting this one. To run a SECOND instrument\n"
            f"     instead, set KALSHI_INSTRUMENT to a different one.\n")
    # Held for the life of the process. Keeping the reference is what keeps the
    # lock: letting `f` be collected closes the fd and releases it.
    _lockfile = f


if ENABLED:
    _claim_dir()

_QUEUE: "queue.Queue[tuple[str, dict] | None]" = queue.Queue(maxsize=10000)
_worker: threading.Thread | None = None
_handles: dict[str, gzip.GzipFile] = {}
_lock = threading.Lock()

# Flush cadence, per stream. quotes/books run into the tens of thousands of
# writes a day and get batched to bound disk I/O; orders and marks are the two
# streams the exit-pricing fix actually depends on (realized slippage, real
# bid at exit time) and are flushed close to immediately. A single flush
# counter shared across all four streams was tried first and is wrong: with
# ~25,000 quotes writes against 6 order writes in one session, the odds an
# order write lands on a shared global threshold are near zero, so the orders
# stream sat unflushed in memory all day — invisible to anything reading the
# file, and one kill -9 away from actually being lost (a graceful shutdown
# still flushes via close(), wired to both KeyboardInterrupt and atexit).
# walls: flushed immediately like orders. Snapshots arrive every ~5 min from a
# standalone poller, so the default (50) would leave hours of irreplaceable
# data unflushed — and unlike quotes it can never be re-fetched, since Deribit
# publishes no historical open interest.
_FLUSH_EVERY = {"orders": 1, "walls": 1, "shadow": 1, "marks": 5,
                "books": 50, "quotes": 200, "universe": 20}
_counts: dict[str, int] = {}

dropped = 0
written = 0


def _path(stream: str, day: str) -> Path:
    return _DIR / f"{stream}_{day}.jsonl.gz"


def _handle(stream: str, day: str):
    """One open handle per stream, rolled when the UTC day changes."""
    key = f"{stream}:{day}"
    h = _handles.get(key)
    if h is None:
        for k in [k for k in _handles if k.startswith(f"{stream}:")]:
            try:
                _handles.pop(k).close()
            except Exception:
                pass
        _DIR.mkdir(exist_ok=True)
        h = gzip.open(_path(stream, day), "at", encoding="utf-8")
        _handles[key] = h
    return h


def _run() -> None:
    global written
    while True:
        item = _QUEUE.get()
        if item is None:
            break
        stream, rec = item
        try:
            day = rec["t"][:10]
            h = _handle(stream, day)
            h.write(json.dumps(rec, separators=(",", ":")) + "\n")
            written += 1
            n = _counts.get(stream, 0) + 1
            _counts[stream] = n
            if n % _FLUSH_EVERY.get(stream, 50) == 0:
                h.flush()
        except Exception:
            pass


def _start() -> None:
    global _worker
    if not ENABLED or _worker is not None:
        return
    with _lock:
        if _worker is not None:
            return
        _worker = threading.Thread(target=_run, daemon=True, name="recorder")
        _worker.start()
        atexit.register(close)


def _emit(stream: str, rec: dict) -> None:
    global dropped
    if not ENABLED:
        return
    if _worker is None:
        _start()
    try:
        _QUEUE.put_nowait((stream, rec))
    except queue.Full:
        dropped += 1


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")


def record_quotes(spot: float, regime: dict, ladder: list) -> None:
    """Scan-tick snapshot: spot, regime read, and every visible ladder row."""
    if not ENABLED:
        return
    _emit("quotes", {
        "t": _now(),
        "spot": round(spot, 2),
        "rg": {
            "r":  regime.get("regime"),
            "d":  regime.get("direction"),
            "v":  regime.get("vol"),
            "vh": regime.get("vol_h"),
            "vr": regime.get("vol_ratio"),
            "vc": regime.get("vol_compression"),
            "z":  regime.get("zscore"),
            "m":  regime.get("mom"),
            # accel = momentum(w/2) - momentum(w). It is the ONLY input to
            # the BREAKOUT branch, and BREAKOUT is the one regime whose
            # `direction` means "decelerating" rather than "price falling".
            # regime.py has always published it; the quotes stream never
            # kept it, so BREAKOUT could not be studied beyond n=6.
            "ac": regime.get("accel"),
        },
        "l": [{
            "tk":   c.get("ticker"),
            "b":    c.get("bid"),
            "a":    c.get("ask"),
            "v":    c.get("vol"),
            "h":    c.get("hours"),
            "lo":   c.get("low"),
            "hi":   c.get("high"),
            "d":    c.get("otm_dist"),
            "itm":  c.get("itm"),
        } for c in ladder],
    })


def record_mark(ticker: str, bid: float, ask: float, hours: float,
                pos: dict, true_prob: float, spot: float) -> None:
    """Per-cycle mark on an open position — the real bid an exit would hit."""
    if not ENABLED:
        return
    _emit("marks", {
        "t":     _now(),
        "tk":    ticker,
        "b":     bid,
        "a":     ask,
        "h":     hours,
        "spot":  round(spot, 2),
        "entry": pos.get("entry"),
        "cnt":   pos.get("count"),
        "peak":  pos.get("peak"),
        "tp":    round(true_prob, 4) if true_prob is not None else None,
        "prior": round(pos.get("prior_prob"), 4) if pos.get("prior_prob") is not None else None,
        "mkt":   round(pos.get("market_prob"), 4) if pos.get("market_prob") is not None else None,
        "post":  round(pos.get("posterior_prob"), 4) if pos.get("posterior_prob") is not None else None,
        "mw":    round(pos.get("market_weight"), 4) if pos.get("market_weight") is not None else None,
        "no":    bool(pos.get("is_no")),
        "sn":    bool(pos.get("is_snipe")),
    })


def record_order(event: str, ticker: str, side: str, bid: float, ask: float,
                 book: dict | None, limit: float, want: int,
                 filled: int, fill_px: float, reason: str = "",
                 true_prob: float | None = None) -> None:
    """Order attempt with the book depth that was standing behind it.

    `book` is the raw orderbook payload ({"yes": [...], "no": [...]}) so
    realized fill price can later be checked against the depth that actually
    existed, rather than assumed from top-of-book.
    """
    if not ENABLED:
        return
    _emit("orders", {
        "t":    _now(),
        "ev":   event,
        "tk":   ticker,
        "side": side,
        "b":    bid,
        "a":    ask,
        "book": book,
        "lim":  limit,
        "want": want,
        "fill": filled,
        "px":   fill_px,
        "why":  reason,
        "tp":   round(true_prob, 4) if true_prob is not None else None,
    })


def record_book(ticker: str, book: dict, bid: float, ask: float,
                hours: float, spot: float, held: bool) -> None:
    """Full resting depth for one contract, sampled on its own cadence.

    Capturing depth only at order moments yields a few dozen snapshots a day —
    enough to measure realized slippage, nowhere near enough to replay fills.
    This stream samples the whole visible ladder plus every open position at
    RECORD_BOOK_INTERVAL, so a replay can walk real resting size at any point
    in the session instead of assuming infinite liquidity at top-of-book.

    Levels are stored raw as the API returns them (price_cents, quantity) for
    both sides. On Kalshi both sides are resting BUY orders — yes_levels are
    bids for YES, no_levels are bids for NO — so an exit's true fill is a walk
    down the side being sold into.
    """
    if not ENABLED:
        return
    _emit("books", {
        "t":    _now(),
        "tk":   ticker,
        "b":    bid,
        "a":    ask,
        "h":    hours,
        "spot": round(spot, 2),
        "held": held,
        "yes":  (book or {}).get("yes") or [],
        "no":   (book or {}).get("no") or [],
    })


def record_universe(spot: float, window: str, markets: list) -> None:
    """Every market in the active expiry window, BEFORE any entry filter.

    The `quotes` stream records the ladder the bot decided to look at — i.e.
    only rows that already survived MAX_ASK, MIN_VOLUME, MAX_SPREAD and the
    rest. That makes it useless for evaluating those filters: asking "should
    MAX_ASK be higher?" against a dataset where every row has ask <= MAX_ASK
    returns 0% blocked by construction. The same censoring killed two separate
    analyses on 2026-08-11 (the NO-side spread gate, and whether buying the
    band containing spot is profitable at 50-85c).

    This stream captures the raw exchange rows for the active window so any
    gate can be re-evaluated against prices the bot never traded. Written on
    the ladder's own cadence, one record per refresh.
    """
    if not ENABLED:
        return
    _emit("universe", {
        "t": _now(),
        "spot": round(spot, 2),
        "win": window,
        "m": [
            {
                "tk": m.get("ticker"),
                "a":  float(m.get("yes_ask_dollars") or 0),
                "b":  float(m.get("yes_bid_dollars") or 0),
                "v":  float(m.get("volume_fp") or 0),
                "lo": m.get("floor_strike"),
                "hi": m.get("cap_strike"),
                "ct": m.get("close_time"),
            }
            for m in markets
        ],
    })


def record_walls(walls: dict) -> None:
    """Deribit options-wall snapshot (see deribit_walls.py).

    Deliberately NOT called from the bot's polling loop — walls come from an
    external API (Deribit), and putting that network call in the trading hot
    path would add latency and a new failure mode to live trading for a signal
    that is not yet validated. `python3 deribit_walls.py --record` runs this
    standalone instead.

    Exists because Deribit's public API exposes only a CURRENT open-interest
    snapshot — there is no historical OI endpoint — so the walls hypothesis
    cannot be backtested against history the way everything else in this repo
    is. The only path to validating it is accruing snapshots forward from now.
    """
    if not ENABLED:
        return
    _emit("walls", {
        "t": _now(),
        "exp": walls["expiry"],
        "spot": round(walls["spot"], 2),
        "h_exp": round(walls["hours_to_expiry"], 3),
        "gex": round(walls["total_signed_gex"], 1),
        # only strikes with real gamma weight — far-OTM rows are ~0 and would
        # bloat every snapshot for no analytical value
        "k": [
            {
                "s": s["strike"], "c": round(s["call_oi"], 1),
                "p": round(s["put_oi"], 1), "iv": round(s["iv"], 4),
                "w": round(s["wall_strength"], 1),
                "d": round(s["dist_pct"], 3),
            }
            for s in walls["strikes"] if s["wall_strength"] > 0
        ],
    })


def close() -> None:
    """Flush and close. Registered atexit; safe to call more than once."""
    if _worker is None:
        return
    try:
        _QUEUE.put_nowait(None)
    except queue.Full:
        pass
    _worker.join(timeout=5)
    for h in list(_handles.values()):
        try:
            h.close()
        except Exception:
            pass
    _handles.clear()


def stats() -> str:
    return f"recorded={written} dropped={dropped}"


def record_shadow(ticker: str, spot: float, regime: dict, hours: float,
                  decision: dict, fresh: tuple, book: dict, would_fill: dict,
                  reason: str = "") -> None:
    """A trade the LOOSER gate set would have taken, priced but not placed.

    WHY THIS EXISTS. The `universe` stream already answers every SELECTION
    question — it is recorded pre-filter, so any gate can be moved and the whole
    history re-scored. What it cannot answer is anything about EXECUTION:
    whether the quote was still there when the order landed, how far a size-11
    order walks the book, what fraction of signals are fillable at all.

    Those only exist when an order is actually attempted, which is why the live
    paper run matters. But the live gates are deliberately tight — roughly six
    signals a day — so execution data accrues far too slowly to say anything.
    As of 2026-08-26 the entire measured estimate of decision-to-execution
    slippage rests on ONE observation (a watchlist fill decided at $0.26 that
    re-quoted at $0.24).

    This stream closes that gap without trading a configuration nobody believes
    in. For every candidate the looser set would take, it captures the same
    three things a real order sees — the decision price, the FRESH quote from
    the same endpoint buy_no() calls, and the full resting book — plus what a
    walk of that book would have filled. That is the execution question,
    answered at whatever rate the loose gates produce, while the real money
    stays on the tight ones.

    It is not a substitute for trading. There is no queue position here, no
    market impact, and the fill is simulated against depth rather than taken.
    But it turns "one observation" into a distribution, which is the difference
    between a guess and a measurement.
    """
    if not ENABLED:
        return
    _emit("shadow", {
        "t":    _now(),
        "tk":   ticker,
        "spot": round(spot, 2),
        "h":    round(hours, 4),
        "rg":   {"r": regime.get("regime"), "z": round(regime.get("zscore") or 0, 3),
                 "v": regime.get("vol"), "m": round(regime.get("mom") or 0, 6)},
        # what the LADDER said when the candidate was selected
        "dec":  decision,
        # what the SAME endpoint buy_no() uses says a moment later
        "fresh": {"b": fresh[0], "a": fresh[1]} if fresh else None,
        "book": book,
        # what walking that book at the intended size would have got
        "fill": would_fill,
        "why":  reason,
    })
