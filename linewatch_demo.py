#!/usr/bin/env python3
"""Reproduce the paused-compaction / SIGKILL linewatch scenario.

Normal invocation::

    python3 -m linewatch_demo

The parent process starts a worker that builds the real three-station scene,
pauses inside ``Station.compact(on_half=...)`` after the first 256-byte half
block, performs the foreground registration and C-card receipt, and then is
killed with SIGKILL.  The parent reopens the original B directory and
re-delivers A's old segment card.  Both required readings must be ``[13, 16]``.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import linewatch

ROOT = Path(__file__).resolve().parent
DEFAULT_DEMO_DIR = ROOT / ".linewatch-demo"
EXPECTED = [13, 16]
PAUSE_TIMEOUT = 15.0


def fmt_interval(values: list[int]) -> str:
    """Format an interval in the task's compact ``[start,end]`` style."""
    return "[" + ",".join(str(value) for value in values) + "]"


def build_scene(base: Path) -> dict[str, Path]:
    """Create A/B/C libraries and the exact cards used by the scenario."""
    if base.exists():
        shutil.rmtree(base)
    base.mkdir(parents=True)

    a_dir = base / "station-a"
    b_dir = base / "station-b"
    c_dir = base / "station-c"
    cards_dir = base / "cards"
    cards_dir.mkdir()

    # A's 12 independently reported channels are 0..11.  Segment k=1 carries
    # channels 8..11; segment k=0 carries 0..7.
    a = linewatch.open(a_dir, "A")
    for channel in range(12):
        a.flag(channel)
    a_card_0 = a.send(0)
    a_card_1 = a.send(1)
    (cards_dir / "a_card_0.bin").write_bytes(a_card_0)
    (cards_dir / "a_card_1.bin").write_bytes(a_card_1)
    a.close()

    # C's disconnected 12-channel discovery is channels 10..12 plus 16..24.
    # Its k=1 card therefore carries new faults exactly at 10, 11 and 12 in
    # the query range 8..15.
    c = linewatch.open(c_dir, "C")
    c_channels = list(range(10, 13)) + list(range(16, 25))
    assert len(c_channels) == 12
    for channel in c_channels:
        c.flag(channel)
    c_card_1 = c.send(1)
    c_card_2 = c.send(2)
    c_card_3 = c.send(3)
    (cards_dir / "c_card_1.bin").write_bytes(c_card_1)
    (cards_dir / "c_card_2.bin").write_bytes(c_card_2)
    (cards_dir / "c_card_3.bin").write_bytes(c_card_3)
    c.close()

    # B receives A's 12-channel report, confirms repair and clears all twelve.
    b = linewatch.open(b_dir, "B")
    b.take(a_card_0)
    b.take(a_card_1)
    for channel in range(12):
        b.clear(channel)

    # Reinserting the same old A cards must not resurrect cleared reports.
    b.take(a_card_0)
    b.take(a_card_1)
    after_a_old = b.best(8, 16)
    print(
        "SCENE after B cleared A's 12 and reinserted A old cards: "
        f"best(8,16)={fmt_interval(after_a_old)}",
        flush=True,
    )
    if after_a_old != [8, 16]:
        raise RuntimeError(f"setup failed: expected [8, 16], got {after_a_old}")

    return {
        "base": base,
        "a_dir": a_dir,
        "b_dir": b_dir,
        "c_dir": c_dir,
        "cards": cards_dir,
        "station_b": b,
        "a_card_1": cards_dir / "a_card_1.bin",
        "c_card_1": cards_dir / "c_card_1.bin",
    }


def run_worker(base: Path) -> int:
    paths = build_scene(base)
    b = paths["station_b"]

    half_entered = threading.Event()

    def on_half() -> None:
        # Keep the compaction checkpoint suspended until the parent SIGKILLs us.
        half_entered.set()
        threading.Event().wait()

    def compact_worker() -> None:
        try:
            b.compact(on_half=on_half)
        except Exception as exc:  # pragma: no cover - reported through stderr
            print(f"COMPACT_ERROR {exc!r}", file=sys.stderr, flush=True)

    compactor = threading.Thread(target=compact_worker, name="linewatch-compact", daemon=True)
    compactor.start()

    if not half_entered.wait(PAUSE_TIMEOUT):
        print("ERROR: compaction callback was never reached", file=sys.stderr)
        return 2

    # Foreground thread/main caller while the compaction callback is paused.
    for channel in range(10):
        b.flag(channel)
    c_card = paths["c_card_1"].read_bytes()
    b.take(c_card)

    pause_reading = b.best(8, 16)
    broad_reading = b.best(0, 64)
    print(
        "PAUSE_READ "
        + json.dumps({"best_8_16": pause_reading, "best_0_64": broad_reading}),
        flush=True,
    )

    # The parent kills this process while on_half is still blocked.
    while True:
        time.sleep(3600)


def run_parent(base: Path) -> int:
    base = base.resolve()
    command = [sys.executable, "-B", "-m", "linewatch_demo", "--worker", "--base", str(base)]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    print(f"linewatch demo directory: {base}")
    print("Starting paused-compaction worker in a real directory...")

    proc = subprocess.Popen(
        command,
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )

    pause_reading: list[int] | None = None
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if line.startswith("PAUSE_READ "):
                payload = json.loads(line[len("PAUSE_READ ") :])
                pause_reading = payload["best_8_16"]
                print(f"  during paused compaction: best(8,16) = {fmt_interval(pause_reading)}")
                print(f"  during paused compaction: best(0,64) = {fmt_interval(payload['best_0_64'])}")
                break
            if line:
                print(f"  worker: {line}")

        if pause_reading is None:
            stderr = proc.stderr.read() if proc.stderr else ""
            print("ERROR: worker did not report a pause reading", file=sys.stderr)
            print(stderr, file=sys.stderr)
            return 2

        b_dir = base / "station-b"
        partial_temp = b_dir / ".linewatch-compact.tmp"
        print("Sending SIGKILL while on_half() remains paused...")
        proc.send_signal(signal.SIGKILL)
        exit_code = proc.wait(timeout=10)
        stderr = proc.stderr.read() if proc.stderr else ""
        if exit_code != -int(signal.SIGKILL):
            print(f"ERROR: worker exit code was {exit_code}, expected SIGKILL", file=sys.stderr)
            if stderr:
                print(stderr, file=sys.stderr)
            return 3

        half_size = partial_temp.stat().st_size if partial_temp.exists() else None
        print(f"  surviving partial compact block size after kill: {half_size} bytes")
        if half_size != 256:
            print("ERROR: expected exactly the synced first 256-byte half block", file=sys.stderr)
            return 4
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    print("Reopening the original B directory in the demo parent...")
    reopened = linewatch.open(base / "station-b", "B")
    try:
        reopen_before_a = reopened.best(8, 16)
        print(f"  after cold reopen, before A old card: best(8,16) = {fmt_interval(reopen_before_a)}")

        a_old_card = (base / "cards" / "a_card_1.bin").read_bytes()
        reopened.take(a_old_card)
        reopen_after_a = reopened.best(8, 16)
        broad_after = reopened.best(0, 64)
        print(f"  after redelivering A old card: best(8,16) = {fmt_interval(reopen_after_a)}")
        print(f"  after redelivering A old card: best(0,64) = {fmt_interval(broad_after)}")
    finally:
        reopened.close()

    ok = (
        pause_reading == EXPECTED
        and reopen_before_a == EXPECTED
        and reopen_after_a == EXPECTED
    )
    if not ok:
        print(
            f"DEMO FAILED: expected {fmt_interval(EXPECTED)}, got pause={fmt_interval(pause_reading)}, "
            f"reopen_before={fmt_interval(reopen_before_a)}, reopen_after={fmt_interval(reopen_after_a)}",
            file=sys.stderr,
        )
        return 1

    print("DEMO PASSED: pause and SIGKILL/reopen readings are both [13,16].")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="linewatch pause/kill demonstration")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--base", default=str(DEFAULT_DEMO_DIR), help="real demo directory")
    args = parser.parse_args(argv)

    base = Path(args.base)
    if args.worker:
        return run_worker(base)
    return run_parent(base)


if __name__ == "__main__":
    raise SystemExit(main())
