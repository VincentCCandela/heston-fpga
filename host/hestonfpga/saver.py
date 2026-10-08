"""Writing to disk without making anything wait for the disk.

    sv = Saver()
    sv.append("ticks.csv", "1791.25,86001.5,0.01\n")     # returns at once
    sv.do(write_table, "prices.csv", table)                # any function, run later on the saver's thread
    sv.close()                                             # at the end: waits until everything is written

One background thread takes the work from a queue, in the order it was
handed over.  The fast path - a market message to the FPGA and back - only
ever puts a line on the queue; if the disk is slow, the queue grows and
nothing else notices.  If the queue is full (the disk has not kept up for a
long time) new work is dropped and counted rather than held up, and an error
on the disk is kept for the summary instead of being raised into the fast
path.
"""
from __future__ import annotations

import os
import queue
import threading
import time
from typing import Callable, Dict, Optional


class Saver:
    def __init__(self, max_pending: int = 200_000, flush_every: float = 1.0):
        self.q: "queue.Queue" = queue.Queue(maxsize=max_pending)
        self.flush_every = flush_every
        self.files: Dict[str, object] = {}
        self.written = 0                    # jobs done
        self.dropped = 0                    # jobs refused because the queue was full
        self.peak = 0                       # most jobs ever waiting
        self.error: Optional[str] = None    # the first thing that went wrong on the disk
        self._closed = False
        self.thread = threading.Thread(target=self._run, name="saver", daemon=True)
        self.thread.start()

    # ---- called from anywhere; never blocks ---------------------------------
    def append(self, path: str, text: str, header: str = ""):
        """Add text to a file.  `header` is written first if the file is new or empty."""
        self._put(("append", path, text, header))

    def do(self, fn: Callable, *args, **kwargs):
        """Run fn(*args, **kwargs) on the saver's thread, after everything queued before it."""
        self._put(("call", fn, args, kwargs))

    def _put(self, job):
        if self._closed:
            raise RuntimeError("the saver is closed")
        try:
            self.q.put_nowait(job)
        except queue.Full:
            self.dropped += 1
            return
        n = self.q.qsize()
        if n > self.peak:
            self.peak = n

    # ---- the saver's thread ------------------------------------------------------
    def _run(self):
        last_flush = time.monotonic()
        while True:
            try:
                job = self.q.get(timeout=self.flush_every)
            except queue.Empty:
                job = None
            if job is not None and job[0] == "stop":
                break
            if job is not None:
                try:
                    if job[0] == "append":
                        _, path, text, header = job
                        f = self.files.get(path)
                        if f is None:
                            d = os.path.dirname(path)
                            if d:
                                os.makedirs(d, exist_ok=True)
                            f = self.files[path] = open(path, "a")
                            if header and f.tell() == 0:
                                f.write(header)
                        f.write(text)
                    else:
                        _, fn, args, kwargs = job
                        fn(*args, **kwargs)
                    self.written += 1
                except Exception as e:      # the disk's problem stays the disk's problem
                    if self.error is None:
                        self.error = f"{type(e).__name__}: {e}"
            now = time.monotonic()
            if job is None or now - last_flush >= self.flush_every:
                self._flush()
                last_flush = now
        self._flush()
        for f in self.files.values():
            try:
                f.close()
            except OSError as e:
                if self.error is None:
                    self.error = f"{type(e).__name__}: {e}"
        self.files.clear()

    def _flush(self):
        for f in self.files.values():
            try:
                f.flush()
            except OSError as e:
                if self.error is None:
                    self.error = f"{type(e).__name__}: {e}"

    # ---- at the end -----------------------------------------------------------------
    def close(self, timeout: Optional[float] = None) -> bool:
        """Write out everything still queued and stop.  Returns False if the
        thread was still busy after `timeout` seconds."""
        if not self._closed:
            self._closed = True
            self.q.put(("stop",))           # behind everything already queued
        self.thread.join(timeout)
        return not self.thread.is_alive()

    def summary(self) -> str:
        s = f"{self.written} writes done in the background, at most {self.peak} waiting at a time"
        if self.dropped:
            s += f"; {self.dropped} DROPPED because the queue was full"
        if self.error:
            s += f"; FIRST ERROR: {self.error}"
        return s
