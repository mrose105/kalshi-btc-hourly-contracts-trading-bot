"""A second instrument must never write into BTC's data.

Running SPX alongside BTC is the point of the instrument profiles, but both
wrote to fixed paths: `recordings/universe_<day>.jsonl.gz` and `trades.csv`. A
second process would have interleaved SPX contracts into the same recording
files and appended SPX fills to the same trade log — silently, with no error,
corrupting 452MB of BTC history and every measurement built on it. Nothing would
have failed loudly; the replays would simply have started returning nonsense.

Two invariants, in order of how much damage breaking them does:

  1. BTC's paths are UNCHANGED. Every existing tool globs `recordings/*.jsonl.gz`
     and reads `trades.csv` directly. If BTC moved, all of that breaks at once.
  2. Any OTHER instrument is namespaced away from those paths.

Run:  python3 test_instrument_isolation.py
"""
import importlib
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('' if cond else ': ' + detail)}")


def paths_for(instrument):
    """(recordings_dir, trade_log) as seen by a fresh import under `instrument`."""
    prev = os.environ.get("KALSHI_INSTRUMENT")
    if instrument is None:
        os.environ.pop("KALSHI_INSTRUMENT", None)
    else:
        os.environ["KALSHI_INSTRUMENT"] = instrument
    try:
        for m in ("kalshi_btc_bot.instrument", "kalshi_btc_bot.config",
                  "kalshi_btc_bot.recorder", "kalshi_btc_bot.portfolio"):
            sys.modules.pop(m, None)
        rec = importlib.import_module("kalshi_btc_bot.recorder")
        pf = importlib.import_module("kalshi_btc_bot.portfolio")
        return Path(rec._DIR), Path(pf._LOG_PATH)
    finally:
        if prev is None:
            os.environ.pop("KALSHI_INSTRUMENT", None)
        else:
            os.environ["KALSHI_INSTRUMENT"] = prev


root = Path(__file__).parent

# ── 1. BTC IS UNCHANGED. This is the one that protects existing history. ─────
for label, inst in (("default (no env var)", None), ("explicit BTC", "BTC")):
    d, log = paths_for(inst)
    check(f"{label}: recordings/ is the bare directory",
          d == root / "recordings", f"got {d}")
    check(f"{label}: trade log is trades.csv",
          log.name == "trades.csv", f"got {log.name}")

# ── 2. ANOTHER INSTRUMENT IS ISOLATED ───────────────────────────────────────
btc_dir, btc_log = paths_for("BTC")
spx_dir, spx_log = paths_for("SPX")
ndx_dir, ndx_log = paths_for("NDX")
check("NDX is isolated from BTC", ndx_dir != btc_dir and ndx_log != btc_log)
check("NDX is isolated from SPX", ndx_dir != spx_dir and ndx_log != spx_log,
      "two index instruments would overwrite each other")
check("SPX recordings land somewhere else", spx_dir != btc_dir, f"both {spx_dir}")
check("SPX trade log is a different file", spx_log != btc_log, f"both {spx_log}")
check("SPX is UNDER recordings/, not beside it",
      btc_dir in spx_dir.parents, f"{spx_dir} is not inside {btc_dir}")
check("SPX trade log names the instrument", "SPX" in spx_log.name, spx_log.name)

# The killer case: a glob of BTC's recordings must not pick up SPX files.
# recordings/SPX/universe_X.jsonl.gz must not match recordings/*.jsonl.gz.
fake = btc_dir / "SPX" / "universe_2026-10-05.jsonl.gz"
check("a BTC glob cannot match an SPX recording",
      fake not in set(btc_dir.glob("*.jsonl.gz")),
      "SPX files would be read as BTC data")

# And the day-file naming the replay uses must still parse for BTC.
sample = btc_dir / "universe_2026-10-05.jsonl.gz"
check("BTC day-file naming is intact",
      sample.stem.split("_")[1][:10] == "2026-10-05",
      "daterange_paths()/_day_of() would break")

check("instrument name is uppercased consistently",
      paths_for("spx")[0] == spx_dir, "lowercase env var took a different path")

# ── 3. THE UI MUST NAME THE INSTRUMENT IT IS TRADING ────────────────────────
# Running three bots side by side, the 2-second header is how a human knows
# which terminal is which. Hardcoded "BTC" there made an NDX window look like a
# BTC one, which is how you act on the wrong book.
import re as _re
app_src = open("kalshi_btc_bot/app.py").read()
pf_src = open("kalshi_btc_bot/portfolio.py").read()
check("the scan header is not hardcoded to BTC",
      'f"[{t}] BTC=' not in app_src,
      "an NDX terminal would print BTC=")
check("the startup banner is not hardcoded to BTC",
      '"  🧠 KALSHI BTC QUANT' not in app_src)
check("the dashboard title is not hardcoded to BTC",
      '💰 BTC QUANT' not in pf_src)
check("the header renders through the instrument",
      "INSTRUMENT.fmt_strike(spot)" in app_src,
      "strike formatting differs: BTC is dollars, indices are points")

# And BTC's rendering must be unchanged, since that is the live bot.
import importlib, os as _os
_prev = _os.environ.get("KALSHI_INSTRUMENT")
_os.environ.pop("KALSHI_INSTRUMENT", None)
for _m in ("kalshi_btc_bot.instrument",):
    sys.modules.pop(_m, None)
_inst = importlib.import_module("kalshi_btc_bot.instrument")
check("BTC still renders with a dollar sign",
      _inst.ACTIVE.fmt_strike(84712.0) == "$84,712",
      _inst.ACTIVE.fmt_strike(84712.0))
if _prev is not None:
    _os.environ["KALSHI_INSTRUMENT"] = _prev

print(f"\n{len(PASS)}/{len(PASS) + len(FAIL)} passed")
sys.exit(1 if FAIL else 0)
