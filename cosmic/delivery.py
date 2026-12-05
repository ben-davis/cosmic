"""Transactional publication and independently acknowledged subscriptions."""

from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cache
from time import time
from typing import Protocol
from uuid import uuid4

from pydantic import TypeAdapter
from sqlalchemy import func, literal, select, true
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from cosmic.delivery_schema import delivery_metadata
from cosmic.delivery_schema import schema_v1 as schema_v1
from cosmic.domain import Event


@dataclass(frozen=True)
class Envelope:
    id: str
    name: str
    payload: dict


@dataclass(frozen=True)
class Delivery:
    subscription: str
    event_id: str
    token: str
    payload: dict
    attempts: int


class DeliverySource(Protocol):
    """Claim committed work and settle it only while the caller owns its lease."""

    def claim(self, subscription: str, event_name: str) -> Delivery | None: ...
    def ack(self, delivery: Delivery) -> None: ...
    def retry(self, delivery: Delivery) -> None: ...


class TransactionalPublisher(Protocol):
    def stage(self, session: Session, events: Iterable[Event], /) -> None: ...


_delivery_id: ContextVar[str] = ContextVar("cosmic_delivery_event_id")


def current_event_id() -> str:
    """The original event ID, stable across retries of a durable handler."""
    return _delivery_id.get()


@cache
def event_codec(event_type: type[Event]) -> TypeAdapter:
    return TypeAdapter(event_type)


def event_name(event_type: type[Event]) -> str:
    """Declare an explicit event_name on a type to decouple it from Python refactors."""
    return getattr(
        event_type, "event_name", f"{event_type.__module__}.{event_type.__qualname__}"
    )


def envelope(event: Event) -> Envelope:
    cls = type(event)
    return Envelope(
        str(uuid4()), event_name(cls), event_codec(cls).dump_python(event, mode="json")
    )


def retry_delay(attempts: int) -> int:
    return min(3600, 2 ** min(attempts, 12))


events = delivery_metadata.tables["cosmic_events"]
deliveries = delivery_metadata.tables["cosmic_deliveries"]


class SQLiteEventStore:
    """Stores facts once in the caller's transaction. Workers open fresh sessions.

    Subscriptions start at the first retained event of their type. A stable
    subscription name resumes its own progress when the consumer restarts.
    Pin schema_v1 in the application's migration; use delivery_metadata for current schema inspection.
    """

    def __init__(
        self,
        session_factory: Callable[[], Session],
        *,
        write_scope: Callable[[], AbstractContextManager] = nullcontext,
        clock: Callable[[], float] = time,
        lease_seconds: float = 900,
    ):
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        self.session_factory = session_factory
        self.write_scope = write_scope
        self.clock = clock
        self.lease_seconds = lease_seconds

    def stage(self, session: Session, new_events: Iterable[Event]) -> None:
        rows = []
        for event in new_events:
            record = envelope(event)
            rows.append(
                {"id": record.id, "name": record.name, "payload": record.payload}
            )
        if rows:
            session.execute(events.insert(), rows)

    @staticmethod
    def outstanding(subscription: str, event_type: type[Event]):
        """Selectable of committed events still owed to a named subscriber."""
        completed = select(deliveries.c.event_id).where(
            deliveries.c.subscription == subscription,
            deliveries.c.event_id == events.c.id,
            deliveries.c.completed.is_(True),
        )
        return select(events).where(events.c.name == event_name(event_type), ~completed.exists())

    def _due(self, subscription: str, event_name: str):
        subscriber = (
            deliveries.c.subscription == subscription,
            deliveries.c.event_name == event_name,
        )
        # New events have monotonically increasing SQLite positions and are
        # claimed in that order. A failed/leased earlier event is tracked
        # separately; it never prevents later events from becoming eligible.
        high_water = (
            select(func.max(deliveries.c.position)).where(*subscriber).scalar_subquery()
        )
        fresh = (
            select(events.c.id, events.c.position)
            .where(
                events.c.name == event_name,
                events.c.position > func.coalesce(high_water, 0),
            )
            .order_by(events.c.position)
            .limit(1)
            .subquery()
        )
        retry = (
            select(deliveries.c.event_id.label("id"), deliveries.c.position)
            .where(
                *subscriber,
                deliveries.c.completed.is_(False),
                deliveries.c.available_at <= self.clock(),
            )
            .order_by(deliveries.c.available_at, deliveries.c.position)
            .limit(1)
            .subquery()
        )

        # Both branches seek through an index and contribute at most one row.
        choices = fresh.select().union_all(retry.select()).subquery()
        return choices.select().order_by(choices.c.position).limit(1)

    def claim(self, subscription: str, event_name: str) -> Delivery | None:
        # An idle reader never needs the write lock. Re-select the actual
        # candidate inside the UPSERT, so competing workers claim distinct rows.
        with self.session_factory() as session:
            if session.scalar(self._due(subscription, event_name)) is None:
                return None

        token = str(uuid4())
        with self.write_scope(), self.session_factory() as session, session.begin():
            expires = self.clock() + self.lease_seconds
            candidate = self._due(subscription, event_name).subquery()
            values = select(
                literal(subscription),
                candidate.c.id,
                literal(event_name),
                candidate.c.position,
                literal(token),
                literal(1),
                literal(expires),
                literal(False),
            ).where(true())  # Disambiguate SQLite's INSERT SELECT ... ON CONFLICT.
            claim = (
                insert(deliveries)
                .from_select(
                    [
                        "subscription",
                        "event_id",
                        "event_name",
                        "position",
                        "token",
                        "attempts",
                        "available_at",
                        "completed",
                    ],
                    values,
                )
                .on_conflict_do_update(
                    index_elements=[deliveries.c.subscription, deliveries.c.event_id],
                    set_={
                        "token": token,
                        "attempts": deliveries.c.attempts + 1,
                        "available_at": expires,
                    },
                )
                .returning(deliveries.c.event_id, deliveries.c.attempts)
            )
            row = session.execute(claim).one_or_none()
            if row is None:
                return None
            event_id, attempts = row
            payload = session.execute(
                select(events.c.payload).where(events.c.id == event_id)
            ).scalar_one()
        return Delivery(subscription, event_id, token, payload, attempts)

    def ack(self, delivery: Delivery) -> None:
        self._settle(delivery, completed=True)

    def retry(self, delivery: Delivery) -> None:
        self._settle(
            delivery, available_at=self.clock() + retry_delay(delivery.attempts)
        )

    def _settle(self, delivery: Delivery, **values) -> None:
        with self.write_scope(), self.session_factory() as session, session.begin():
            session.execute(
                deliveries.update()
                .where(
                    deliveries.c.subscription == delivery.subscription,
                    deliveries.c.event_id == delivery.event_id,
                    deliveries.c.token == delivery.token,
                )
                .values(token=None, **values)
            )
