"""Independent reads at once (round 956: one helper for the four copies rounds 952 to 954 wrote).

channel_rules.together, measurement_v2._together, dashboard.together and business_overview._together
are all this function, so a page that runs reads at once does it one way. Each read runs on its own
thread in a copy of this request's context (its read ages and request state go with it); the answers
come back in the order asked, and the first failure in that order is raised once every read has
finished. One read, or a read whose thread cannot start, runs on the calling thread.

No pool: a call nested inside another call, or inside a pool's worker, can never wait on a worker that
is waiting on it. No lock is held while a read runs. A call holds at most one short lived thread per
read, almost always waiting on the network.

Round 989 (circles audit Nov 28, Ready 11): a cap, not a pool. At most MAX_THREADS of these read threads
run at once in a process (SEPT_READ_THREADS overrides; at least 1). A read that finds the cap full is
never queued and never waits for a slot: it runs on the calling thread, exactly as a read whose thread
cannot start always has, so nesting still cannot deadlock and a burst of pages can no longer start an
unbounded number of threads.
"""
from __future__ import annotations

import contextvars
import os
import sys
import threading

DEFAULT_MAX_THREADS = 64


def _max_threads() -> int:
    try:
        n = int(str(os.environ.get("SEPT_READ_THREADS", "")).strip() or DEFAULT_MAX_THREADS)
    except ValueError:
        n = DEFAULT_MAX_THREADS
    return max(1, n)


MAX_THREADS = _max_threads()
_SLOTS = threading.BoundedSemaphore(MAX_THREADS)


def _start(target, args, name):
    """A started daemon thread that gives its slot back when it ends, or None (cap full, or no thread
    could start; the slot is given back at once). A slot is taken without waiting, and given back to
    the same semaphore it was taken from (review R989-3)."""
    slots = _SLOTS
    if not slots.acquire(blocking=False):
        return None

    def run():
        try:
            target(*args)
        finally:
            slots.release()
    t = threading.Thread(target=run, daemon=True, name=name)
    try:
        t.start()
    except BaseException:   # review R952-2: no thread could start (review R989-2: whatever stopped it)
        slots.release()
        if not isinstance(sys.exc_info()[1], Exception):
            raise
        return None
    return t


class Begun:
    """One read started now and answered later (round 964). `result()` waits for it and returns its
    answer or raises its failure. A handle nobody asks lets its thread finish on its own and is never
    waited for. If no thread could start, the read runs on the first `result()`, or never."""

    def __init__(self, read):
        self._read, self._answer, self._failure, self._thread = read, None, None, None
        ctx = contextvars.copy_context()

        def run():
            try:
                self._answer = ctx.run(read)
            except BaseException as exc:  # noqa: BLE001 - raised by result(), if anyone asks
                self._failure = exc
        # Round 989: cap full or no thread could start: the read waits for result(), as before.
        self._thread = _start(run, (), "read-begun")

    @property
    def started(self) -> bool:
        """Whether the read is running on its own thread (False: it waits for result())."""
        return bool(self._thread)

    def result(self):
        if self._thread is None:
            self._thread = False
            return self._read()
        if self._thread is False:
            raise RuntimeError("result() of a read that ran on the calling thread was already taken")
        self._thread.join()
        if self._failure is not None:
            raise self._failure
        return self._answer


def begin(read):
    """Start `read` now on its own thread in a copy of this context; ask the handle for its answer."""
    return Begun(read)


def together(*reads):
    """Run each callable in `reads` at once; return their answers in the order given."""
    if len(reads) < 2:
        return [r() for r in reads]
    answers, failures, threads = [None] * len(reads), [None] * len(reads), []

    def run(i, read, ctx):
        try:
            answers[i] = ctx.run(read)
        except BaseException as exc:  # noqa: BLE001 - raised below, in the order asked
            failures[i] = exc
    for i, read in enumerate(reads):
        t = _start(run, (i, read, contextvars.copy_context()), f"read-{i}")
        if t is None:   # round 989: cap full (or review R952-2: no thread), so this read runs here, once
            run(i, read, contextvars.copy_context())
            continue
        threads.append(t)
    for t in threads:
        t.join()
    for exc in failures:
        if exc is not None:
            raise exc
    return answers
