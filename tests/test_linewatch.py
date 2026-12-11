"""Regression and acceptance tests for the linewatch library."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import linewatch  # noqa: E402
from linewatch.core import decode_card  # noqa: E402


class BasicReadingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.directory = Path(self._temp.name)
        self.station = linewatch.open(self.directory, "B")

    def tearDown(self) -> None:
        self.station.close()
        self._temp.cleanup()

    def test_first_open_all_channels_available(self) -> None:
        self.assertEqual(self.station.best(0, 64), [0, 64])
        self.assertEqual(self.station.best(8, 16), [8, 16])
        self.assertIsNone(self.station.flag(0))
        self.assertIsNone(self.station.clear(0))

    def test_longest_run_tie_goes_left(self) -> None:
        for i in (2, 3, 6, 7):
            self.station.flag(i)
        self.assertEqual(self.station.best(0, 8), [0, 2])

    def test_longest_run_and_empty_result(self) -> None:
        for i in (1, 2, 4):
            self.station.flag(i)
        # Available runs in [0, 8): [0,1), [3,4), [5,8); longest is [5,8).
        self.assertEqual(self.station.best(0, 8), [5, 8])
        for i in range(0, 8):
            self.station.flag(i)
        self.assertEqual(self.station.best(0, 8), [])

    def test_query_is_restricted_to_endpoint(self) -> None:
        self.station.flag(15)
        self.assertEqual(self.station.best(8, 16), [8, 15])
        self.assertEqual(self.station.best(15, 16), [])
        self.assertEqual(self.station.best(16, 64), [16, 64])

    def test_invalid_arguments_preserve_state(self) -> None:
        self.station.flag(5)
        invalid_calls = [
            lambda: self.station.flag(-1),
            lambda: self.station.flag(64),
            lambda: self.station.clear(-1),
            lambda: self.station.clear(64),
            lambda: self.station.send(-1),
            lambda: self.station.send(8),
            lambda: self.station.best(-1, 64),
            lambda: self.station.best(0, 65),
            lambda: self.station.best(3, 2),
        ]
        for call in invalid_calls:
            with self.subTest(call=call):
                with self.assertRaises(ValueError):
                    call()
        self.assertEqual(self.station.best(0, 6), [0, 5])
        self.assertEqual(self.station.best(6, 64), [6, 64])
        with self.assertRaises(ValueError):
            self.station.take(b"not a card")
        self.assertEqual(self.station.best(0, 6), [0, 5])


class PersistenceTests(unittest.TestCase):
    def test_reopen_continues_inspection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            station = linewatch.open(directory, "A")
            station.flag(0)
            station.flag(10)
            station.clear(0)
            station.close()

            reopened = linewatch.open(directory, "A")
            self.assertEqual(reopened.best(0, 11), [0, 10])
            self.assertEqual(reopened.best(11, 64), [11, 64])
            reopened.close()

    def test_received_card_survives_reopen_and_repeat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = linewatch.open(root / "A", "A")
            source.flag(12)
            card = source.send(1)
            source.close()

            receiver = linewatch.open(root / "B", "B")
            receiver.take(card)
            receiver.close()

            reopened = linewatch.open(root / "B", "B")
            self.assertEqual(reopened.best(8, 16), [8, 12])
            reopened.take(card)
            self.assertEqual(reopened.best(8, 16), [8, 12])
            reopened.close()

    def test_sent_old_card_after_clear_does_not_resurrect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            station = linewatch.open(directory, "A")
            station.flag(12)
            card = station.send(1)
            station.clear(12)
            station.close()

            reopened = linewatch.open(directory, "A")
            reopened.take(card)
            self.assertEqual(reopened.best(8, 16), [8, 16])
            reopened.take(card)
            self.assertEqual(reopened.best(8, 16), [8, 16])
            reopened.close()


class CardProtocolTests(unittest.TestCase):
    def test_card_size_and_block_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = linewatch.open(root / "A", "A")
            cards = []
            for k in range(8):
                source.flag(8 * k + 1)
                card = source.send(k)
                self.assertLessEqual(len(card), 256)
                _, _, block, _, _ = decode_card(card)
                self.assertEqual(block, k)
                cards.append(card)
            source.close()

            receiver = linewatch.open(root / "B", "B")
            receiver.take(cards[1])  # channel 9
            self.assertEqual(receiver.best(8, 10), [8, 9])
            self.assertEqual(receiver.best(10, 16), [10, 16])
            receiver.take(cards[0])  # channel 1
            self.assertEqual(receiver.best(0, 2), [0, 1])
            self.assertEqual(receiver.best(2, 8), [2, 8])
            receiver.take(cards[1])  # repeat
            self.assertEqual(receiver.best(8, 10), [8, 9])
            receiver.close()

    def test_third_station_relay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = linewatch.open(root / "A", "A")
            a.flag(12)
            original = a.send(1)
            a.close()

            c = linewatch.open(root / "C", "C")
            c.take(original)
            relayed_card = c.send(1)
            c.close()

            b = linewatch.open(root / "B", "B")
            b.take(relayed_card)
            self.assertEqual(b.best(12, 13), [])
            # The original byte record can also be forwarded directly.
            b.take(original)
            self.assertEqual(b.best(12, 13), [])
            b.close()

    def test_out_of_order_two_a_reports(self) -> None:
        """The earlier three-channel card must still apply after the later card."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = linewatch.open(root / "A", "A")

            for channel in (0, 1, 2):
                a.flag(channel)
            first_card = a.send(0)

            for channel in range(8, 20):  # 12 later channels
                a.flag(channel)
            later_k1 = a.send(1)
            later_k2 = a.send(2)
            a.close()

            b = linewatch.open(root / "B", "B")
            b.take(later_k1)
            b.take(later_k2)
            self.assertEqual(b.best(8, 20), [])

            b.take(first_card)
            self.assertEqual(b.best(0, 3), [])
            self.assertEqual(b.best(3, 8), [3, 8])
            b.close()

    def test_narrative_a_old_card_then_c_card(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = linewatch.open(root / "A", "A")
            c = linewatch.open(root / "C", "C")
            for channel in range(12, 24):
                a.flag(channel)
                c.flag(channel)
            a_k1 = a.send(1)
            a_k2 = a.send(2)
            c_k1 = c.send(1)
            a.close()
            c.close()

            b = linewatch.open(root / "B", "B")
            b.take(a_k1)
            b.take(a_k2)
            for channel in range(12, 24):
                b.clear(channel)

            b.take(a_k1)
            b.take(a_k2)
            self.assertEqual(b.best(8, 16), [8, 16])

            b.take(c_k1)
            self.assertEqual(b.best(8, 16), [8, 12])
            b.close()


class CompactionTests(unittest.TestCase):
    def test_256_rounds_compacts_below_16k_and_old_cards_stay_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "station"
            station = linewatch.open(directory, "X")

            first_cards: list[bytes] = []
            for k in range(8):
                for j in range(8):
                    station.flag(8 * k + j)
                first_cards.append(station.send(k))

            for channel in range(64):
                for _ in range(256):
                    station.flag(channel)
                    station.clear(channel)

            station.compact()
            total_logical = sum(
                path.stat().st_size
                for path in directory.rglob("*")
                if path.is_file()
            )
            self.assertLessEqual(total_logical, 16 * 1024)
            station.close()

            reopened = linewatch.open(directory, "X")
            for card in first_cards:
                reopened.take(card)
            self.assertEqual(reopened.best(0, 64), [0, 64])
            reopened.close()

    def test_half_block_callback_allows_concurrent_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "B"

            source = linewatch.open(root / "A", "A")
            source.flag(15)
            external_card = source.send(1)
            source.close()

            station = linewatch.open(directory, "B")
            entered = threading.Event()
            release = threading.Event()

            def on_half() -> None:
                entered.set()
                self.assertTrue(release.wait(10))

            compactor = threading.Thread(target=station.compact, args=(on_half,))
            compactor.start()
            self.assertTrue(entered.wait(10))

            partial = directory / ".linewatch-compact.tmp"
            self.assertTrue(partial.exists())
            self.assertEqual(partial.stat().st_size, 256)

            station.flag(9)
            station.take(external_card)
            self.assertEqual(station.best(8, 16), [10, 15])

            release.set()
            compactor.join(10)
            self.assertFalse(compactor.is_alive())
            station.close()

            reopened = linewatch.open(directory, "B")
            self.assertEqual(reopened.best(8, 16), [10, 15])
            reopened.close()


class DemoSubprocessTests(unittest.TestCase):
    def test_declared_demo_reproduces_kill_and_reopen(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", "-m", "linewatch_demo"],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            msg=f"demo failed\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        self.assertIn("during paused compaction: best(8,16) = [13,16]", result.stdout)
        self.assertIn("after redelivering A old card: best(8,16) = [13,16]", result.stdout)
        self.assertIn("DEMO PASSED", result.stdout)
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
