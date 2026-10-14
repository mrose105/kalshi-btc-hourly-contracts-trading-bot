"""Two recorders for one instrument must not both start.

THE FAILURE THIS EXISTS FOR. A second SPX process appended to the same
recordings/SPX/universe_<day>.jsonl.gz as the user's instance for three days.
gzip has no record framing, so two appenders interleave members and flush
mid-stream: the file stays openable, most of it decompresses, and the middle is
garbage. SPX lost 3 of 4 days — 118, 31 and 117 rows where a full day is ~17,000
— and nothing raised. The damage surfaced three days later as a reader crash.

Namespacing (test_instrument_isolation.py) stops BTC and SPX colliding. It does
nothing about two instances of the SAME instrument, which is the case that
actually did the damage.

WHY A SUBPROCESS. fcntl.flock is per open file description, and the semantics
that matter here only appear across processes:

  - a second process must be REFUSED while the first lives
  - the lock must be released on exit AND on kill -9, with no stale state left
    behind, so a crashed bot never blocks its own restart

Nothing in-process can show either. A same-process re-acquire would succeed (the
kernel treats it as the same lock holder) and would pass a test that proves
nothing. So each case below runs a real `python3 -c` child.

These children write into a TEMPORARY recordings dir, never the live one: they
import the recorder for real, and recorder._DIR is where it would create files.

Run:  python3 test_recorder_lock.py
"""
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).parent
PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('' if cond else ': ' + detail)}")


# A child that claims the lock, says so, then waits to be told to stop. Pointing
# recorder._DIR at a temp dir BEFORE _claim_dir() runs keeps the live recordings
# untouched; recorder is imported with KALSHI_RECORD unset so that import does
# not claim the real directory, then the lock is claimed explicitly.
HOLDER = """
import os, sys, time
sys.path.insert(0, {root!r})
os.environ.pop("KALSHI_RECORD", None)
from pathlib import Path
from kalshi_btc_bot import recorder
recorder._DIR = Path({tmp!r})
recorder._claim_dir()
print("LOCKED", flush=True)
time.sleep(600)
"""

# Same claim, but exits the moment it has an answer, so a SUCCESSFUL claim is
# observable as rc == 0 instead of hanging.
CLAIMANT = HOLDER.replace('time.sleep(600)', 'pass')


def spawn(tmp):
    return subprocess.Popen(
        [sys.executable, "-c", HOLDER.format(root=str(ROOT), tmp=str(tmp))],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def wait_locked(p, timeout=20):
    """Block until the child reports it holds the lock."""
    end = time.time() + timeout
    while time.time() < end:
        line = p.stdout.readline()
        if line.strip() == "LOCKED":
            return True
        if p.poll() is not None:
            return False
    return False


def try_claim(tmp, timeout=20):
    """Run a claimant that exits as soon as it knows. (rc, output)

    Deliberately NOT the HOLDER script: that sleeps once it has the lock, so
    reusing it here hangs on exactly the cases that are supposed to succeed.
    """
    r = subprocess.run(
        [sys.executable, "-c", CLAIMANT.format(root=str(ROOT), tmp=str(tmp))],
        capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stderr or "") + (r.stdout or "")


with tempfile.TemporaryDirectory() as td:
    tmp = Path(td) / "recordings"

    # ── 1. THE SECOND INSTANCE IS REFUSED WHILE THE FIRST IS ALIVE ──────────
    holder = spawn(tmp)
    try:
        check("first recorder claims the directory", wait_locked(holder),
              (holder.stderr.read() if holder.poll() is not None else "timed out"))
        check("the lock file is created", (tmp / ".recorder.lock").exists())
        check("the lock file cannot be mistaken for data",
              not list(tmp.glob("*.jsonl.gz")),
              "a recordings glob would pick it up")

        rc, err = try_claim(tmp)
        check("a second recorder refuses to start", rc != 0,
              "it started anyway — it would co-write the same gzip files")
        check("the refusal says what went wrong", "Another" in err and "corrupt" in err,
              err.strip()[:160])
        check("the refusal says not to use ps", "do NOT use ps" in err,
              "the sandbox reports every process dead; a user told to check "
              "with ps concludes it is safe to start a second one")
    finally:
        holder.terminate()
        holder.wait(timeout=10)

    # ── 2. A DEAD RECORDER MUST NOT BLOCK ITS OWN RESTART ───────────────────
    # The whole reason this is an flock and not a pidfile. A pidfile left by a
    # crash has to be judged stale, and judging a LIVE process stale is the
    # corruption we are preventing. The kernel releases an flock on any exit.
    check("the lock file survives the holder (it is not cleaned up)",
          (tmp / ".recorder.lock").exists(),
          "if it were deleted this test would prove nothing about staleness")
    rc, err = try_claim(tmp)
    check("a graceful exit releases the lock", rc == 0, err.strip()[:200])

    # kill -9: no atexit, no unwinding, nothing gets a chance to tidy up.
    holder = spawn(tmp)
    assert wait_locked(holder)
    os.kill(holder.pid, signal.SIGKILL)
    holder.wait(timeout=10)
    rc, err = try_claim(tmp)
    check("kill -9 releases the lock too", rc == 0,
          "a crashed bot would refuse to restart: " + err.strip()[:160])

# ── 3. A DIFFERENT INSTRUMENT IS A DIFFERENT LOCK ───────────────────────────
# The lock lives in _DIR, which is already per-instrument, so BTC and SPX must
# be able to hold theirs at the same time. If this failed, the lock would have
# undone the point of the namespacing.
with tempfile.TemporaryDirectory() as td:
    a, b = Path(td) / "recordings", Path(td) / "recordings" / "SPX"
    holder = spawn(a)
    try:
        assert wait_locked(holder)
        rc, err = try_claim(b)
        check("a second INSTRUMENT still starts alongside the first", rc == 0,
              "BTC would block SPX: " + err.strip()[:160])
    finally:
        holder.terminate()
        holder.wait(timeout=10)

# ── 4. RECORDING DISABLED CLAIMS NOTHING ────────────────────────────────────
# Every test file and offline tool imports the recorder. If import claimed the
# lock unconditionally, running a replay would lock out the live bot's restart.
src = (ROOT / "kalshi_btc_bot" / "recorder.py").read_text()
check("the claim is guarded by ENABLED",
      "if ENABLED:\n    _claim_dir()" in src,
      "an offline tool's import would lock the live bot out")
check("the lock handle is held at module scope",
      "_lockfile = f" in src,
      "a local file object would be collected and release the lock")

print(f"\n{len(PASS)}/{len(PASS) + len(FAIL)} passed")
sys.exit(1 if FAIL else 0)
