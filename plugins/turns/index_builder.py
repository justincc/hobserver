"""Long index refreshes, run on a thread so that pages keep being answered.

Bringing the ATOF index up to date is usually a stat and a few lines read, and
runs inside the request that needs it. A rebuild reads the whole log, which
takes minutes on a large one. `IndexBuilder` runs that kind in the background
and raises `IndexBuilding` to any request that needs the index meanwhile; the
Turns tab answers it with a holding page.
"""

from __future__ import annotations

import sys
import threading
import time
from typing import Callable, Optional

from plugins.turns.atof_index import AtofIndex, IndexState, LongRefresh

# The most log a request reads for itself, roughly half a second's worth. A
# refresh with more than this to read goes to the background thread.
INLINE_MAX_BYTES = 50_000_000

# How far through a refresh its own speed becomes the better guide to the time
# left than the last rebuild's.
_OWN_SPEED_FROM = 0.05


# Python's thread switch interval while a build runs. The build is nearly all
# Python, and a page reading SQLite hands over the interpreter at every row and
# waits this long to get it back, so the default 5 ms makes a page of a few
# thousand rows take tens of seconds.
BUILD_SWITCH_INTERVAL = 0.0002


class IndexBuilding(Exception):
    """The index is being brought up to date and cannot be read yet."""

    def __init__(self, build: "Build"):
        super().__init__("the ATOF index is being built")
        self.build = build


class Build:
    """One background refresh: why it is running and how far it has got."""

    def __init__(self, index: AtofIndex, due: LongRefresh):
        self.index = index
        self.reason = due.reason
        self.size = due.size
        # Asked for before the refresh starts, since that holds the index's
        # lock until it is done.
        self.estimate = index.rebuild_seconds_estimate(due.size)
        self.started = time.monotonic()
        self.thread: Optional[threading.Thread] = None

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started

    @property
    def fraction(self) -> float:
        """How much of the log to read has been read, from 0 to 1."""
        return min(self.index.bytes_read / self.size, 1.0) if self.size else 1.0

    @property
    def seconds_left(self) -> Optional[float]:
        """Roughly how long is left, or None while there is nothing to
        estimate it from."""
        done = self.fraction
        if done >= _OWN_SPEED_FROM:
            return self.elapsed * (1 - done) / done
        if self.estimate is None:
            return None
        return max(self.estimate - self.elapsed, 0.0)


class IndexBuilder:
    """Refreshes one index, in the request or in the background by size.

    `on_start(build)`, `on_done(build, state)` and `on_error(exc)` are called
    around a background refresh, for the console.
    """

    def __init__(self, index: AtofIndex, on_start: Callable,
                 on_done: Callable, on_error: Callable,
                 max_bytes: Optional[int] = None):
        self.index = index
        self._on_start = on_start
        self._on_done = on_done
        self._on_error = on_error
        self.max_bytes = INLINE_MAX_BYTES if max_bytes is None else max_bytes
        # Held across the check for a running build and the inline refresh, so
        # no request can start waiting on the index's lock behind a build.
        self._lock = threading.Lock()
        self._build: Optional[Build] = None
        self._error: Optional[Exception] = None

    @property
    def building(self) -> Optional[Build]:
        """The background refresh now running, if there is one."""
        build = self._build
        return build if build and build.thread.is_alive() else None

    def refresh(self) -> IndexState:
        """The index's state once it is current. Raises `IndexBuilding` while
        a background refresh runs, starting one if it is needed, and raises
        once the error that ended a failed one."""
        with self._lock:
            if self.building:
                raise IndexBuilding(self.building)
            if self._error is not None:
                error, self._error = self._error, None
                raise error
            try:
                return self.index.refresh(self.max_bytes)
            except LongRefresh as due:
                build = Build(self.index, due)
                self._on_start(build)
                self.index.bytes_read = 0
                # A daemon, so stopping hobserver does not wait for it; an
                # index left part-built is rebuilt at the next start.
                build.thread = threading.Thread(
                    target=self._run, args=(build,), name="atof-index",
                    daemon=True)
                build.thread.start()
                self._build = build
        raise IndexBuilding(build)

    def _run(self, build: Build) -> None:
        interval = sys.getswitchinterval()
        sys.setswitchinterval(BUILD_SWITCH_INTERVAL)
        try:
            state = self.index.refresh()
        except Exception as exc:  # noqa: BLE001 - reported to the next request
            self._error = exc
            self._on_error(exc)
        else:
            self._on_done(build, state)
        finally:
            sys.setswitchinterval(interval)
