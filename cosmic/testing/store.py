"""Committed in-memory aggregate snapshots and durable subscription state for tests."""

from copy import deepcopy
from dataclasses import dataclass
from threading import Lock
from time import time
from uuid import uuid4

from cosmic.delivery import Delivery, Envelope, envelope, retry_delay


@dataclass
class _Receipt:
    attempts: int
    token: str | None
    available_at: float
    complete: bool = False


class MemoryStore:
    """Share one store between UoWs and the bus; a new store is an empty database.

    Each transaction gets a private object graph. An overlapping writer must retry
    its transaction on conflict, so a stale snapshot can never undo another commit.
    Delivery receipts live separately from these snapshots: a slow subscriber can
    never overwrite acknowledgments or retry state by committing domain changes.
    """

    def __init__(self, *, clock=time, lease_seconds=900, **items):
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        self.clock = clock
        self.lease_seconds = lease_seconds
        self._lock = Lock()
        self._version = 0
        self._rows = deepcopy({name: list(rows) for name, rows in items.items()})
        self._events: list[Envelope] = []
        self._receipts: dict[tuple[str, str], _Receipt] = {}

    def _snapshot(self):
        with self._lock:
            return self._version, deepcopy(self._rows)

    def _commit(self, version, rows, events):
        with self._lock:
            if version != self._version:
                raise RuntimeError("stale in-memory transaction; retry with a fresh snapshot")
            # Complete both potentially failing copies before publishing either.
            published = [envelope(event) for event in events]
            committed = deepcopy(rows)
            self._rows = committed
            self._events.extend(published)
            self._version += 1
            return self._version

    def claim(self, subscription: str, event_name: str) -> Delivery | None:
        with self._lock:
            now = self.clock()
            for event in self._events:
                if event.name != event_name:
                    continue
                key = subscription, event.id
                previous = self._receipts.get(key)
                if previous and (previous.complete or previous.available_at > now):
                    continue
                attempts = previous.attempts + 1 if previous else 1
                token = str(uuid4())
                self._receipts[key] = _Receipt(attempts, token, now + self.lease_seconds)
                return Delivery(
                    subscription=subscription,
                    event_id=event.id,
                    token=token,
                    payload=deepcopy(event.payload),
                    attempts=attempts,
                )
            return None

    def ack(self, delivery: Delivery) -> None:
        with self._lock:
            receipt = self._receipts.get((delivery.subscription, delivery.event_id))
            if receipt is not None and receipt.token == delivery.token:
                receipt.complete = True
                receipt.token = None

    def retry(self, delivery: Delivery) -> None:
        with self._lock:
            receipt = self._receipts.get((delivery.subscription, delivery.event_id))
            if receipt is not None and receipt.token == delivery.token:
                receipt.available_at = self.clock() + retry_delay(receipt.attempts)
                receipt.token = None
