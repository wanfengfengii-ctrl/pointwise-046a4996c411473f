# linewatch

`linewatch` is a small persistent Python library for three offline inspection
stations (A/B/C) working on one 64-channel geophone line. It uses only the
Python standard library.

## API

```python
import linewatch

station = linewatch.open("/var/lib/linewatch/B", "B")

station.flag(8)          # register one new local fault report
station.clear(8)         # clear all reports for channel 8 known here now
station.best(8, 16)      # longest available run in [8, 16), e.g. [8, 12]

card = station.send(1)  # <=256-byte card for channels 8..15
other_station.take(card) # apply a received/relayed/repeated card
station.compact()        # rewrite the directory into a small snapshot
```

`best(lo, hi)` returns `[start, exclusive_end]`; ties choose the leftmost run and
an empty result is `[]`. Out-of-range channel, segment or endpoint arguments
raise `ValueError` without changing state.

Cards are self-contained, checksummed records. A card affects only its own
eight-channel segment; byte-identical repeats are idempotent. Distinct late
cards are still applied, so an older three-channel card received after a newer
twelve-channel card still registers its three faults.

## Persistence and compaction

Each station has its own directory. Every returned `flag`, `clear` and `take`
is appended as one CRC-framed journal record before the call returns; recovery
discards a torn tail after a process kill. `compact()` writes a snapshot and
resets the journal. After the specified 64 channels x 256 register/clear
rounds, the directory's regular-file logical size is only the 512-byte snapshot
plus zero-length bookkeeping files, well under 16 KiB.

`compact(on_half=callback)` writes and fsyncs the first 256 bytes of the first
512-byte compact block, invokes `callback()`, and only then writes the remainder.
The state lock is not held during the callback, so other threads can register,
receive cards and query.

## Runtime entries

- Verify: `python3 -B -m unittest discover -s tests -v`
- Demo: `python3 -m linewatch_demo`

The demo creates a real directory under `.linewatch-demo/`, pauses compaction
inside `on_half`, performs the required foreground work, reports
`best(8,16) = [13,16]`, SIGKILLs the worker while the half block is paused,
reopens the original directory, redelivers A's old card, and reports
`[13,16]` again. It exits non-zero if any required reading is wrong.
