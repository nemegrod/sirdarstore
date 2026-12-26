"""Keeps a read from seeing a write half applied.

Oxigraph gives a query the store as it was when the query was started, and it
shows a single write step whole. A write here is many steps: the statements,
then what follows from them. A query started in the middle would see some of
the steps. The gate is how that is avoided without a lock that reads hold:

- The writer closes the gate before its first step and opens it after its last.
- A read is started when the gate is open. If the gate was closed, or closed
  and opened, while the read was being started, the read is started again.
- A read that was started in vain twice asks the writer to wait: the next
  write then begins when that read has been started. Only such reads hold a
  write back, and a waiting writer goes before reads that ask later.

One thread writes at a time (the engine's write lock); any number read.
"""

from __future__ import annotations

import threading
from typing import Callable, TypeVar

T = TypeVar("T")


class Gate:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._turn = 0  # odd while a write is being applied
        self._waited_for = 0  # reads being started that the writer waits for
        self._closing = False

    @property
    def closed(self) -> bool:
        return bool(self._turn % 2)

    def close(self) -> None:
        """The writer is about to change the store. Closing a closed gate does nothing."""
        with self._cond:
            if self._turn % 2:
                return
            self._closing = True
            while self._waited_for:
                self._cond.wait()
            self._closing = False
            self._turn += 1

    def open(self) -> None:
        """The store is whole again. Opening an open gate does nothing."""
        with self._cond:
            if self._turn % 2:
                self._turn += 1
                self._cond.notify_all()

    def read(self, start: Callable[[], T]) -> T:
        """Runs `start`, which starts a read of the store, at a moment when no write is half applied."""
        for _ in range(2):
            with self._cond:
                while self._turn % 2:
                    self._cond.wait()
                turn = self._turn
            result = start()
            with self._cond:
                if self._turn == turn:
                    return result
        with self._cond:
            while self._turn % 2 or self._closing:
                self._cond.wait()
            self._waited_for += 1
        try:
            return start()
        finally:
            with self._cond:
                self._waited_for -= 1
                self._cond.notify_all()
