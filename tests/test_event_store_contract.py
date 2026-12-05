"""A UoW + subscription contract for the memory and SQLite adapters."""

from dataclasses import dataclass

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cosmic import Event, SqlAlchemyUnitOfWork
from cosmic.delivery import SQLiteEventStore, delivery_metadata, event_name
from cosmic.testing import InMemoryUnitOfWork, MemoryStore
from tests.resources.sqlalchemy_base import Base
from tests.resources.sqlalchemy_models import Comet, CometRepo


@dataclass(frozen=True)
class Discovered(Event):
    name: str


class SqlWork(SqlAlchemyUnitOfWork):
    repos = {"comets": CometRepo}


class MemoryWork(InMemoryUnitOfWork):
    repos = {"comets": None}


class Clock:
    now = 0

    def __call__(self):
        return self.now


@pytest.fixture(params=["memory", "sqlite"])
def backend(request, tmp_path):
    clock = Clock()
    if request.param == "memory":
        store = MemoryStore(clock=clock, lease_seconds=10)
        yield store, lambda: MemoryWork(store=store), clock
        return

    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    delivery_metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    store = SQLiteEventStore(sessions, clock=clock, lease_seconds=10)
    try:
        yield store, lambda: SqlWork(sessions, publisher=store), clock
    finally:
        engine.dispose()


def test_aggregate_and_event_become_visible_together(backend):
    store, work, _ = backend
    name = event_name(Discovered)
    comet = Comet(name="Halley")
    with work() as writer:
        writer.comets.add(comet)
        comet.record(Discovered(comet.name))
        assert store.claim("catalogue", name) is None
        with work() as reader:
            assert reader.comets.find_one(name="Halley") is None
        writer.commit()

    with work() as reader:
        assert reader.comets.get(comet.id).name == "Halley"
    message = store.claim("catalogue", name)
    assert message.payload == {"name": "Halley"}
    store.ack(message)
    with work() as writer:
        previous = writer.comets.get(comet.id)
        previous.name = "Discarded"
        previous.record(Discovered(previous.name))
        # Ordinary exit without commit rolls back both changes.
    with work() as reader:
        assert reader.comets.get(comet.id).name == "Halley"
    assert store.claim("catalogue", name) is None


def test_independent_retries_and_expired_claims(backend):
    store, work, clock = backend
    name = event_name(Discovered)
    with work() as writer:
        comet = Comet(name="Halley")
        writer.comets.add(comet)
        comet.record(Discovered(comet.name))
        writer.commit()

    indexed = store.claim("catalogue", name)
    failed = store.claim("artwork", name)
    assert indexed.event_id == failed.event_id
    store.ack(indexed)
    store.retry(failed)
    assert store.claim("artwork", name) is None
    clock.now = 2
    second = store.claim("artwork", name)
    assert second.event_id == failed.event_id and second.attempts == 2
    assert store.claim("artwork", name) is None

    # The worker disappears. Its expired lease cannot settle a newer worker's claim.
    clock.now = 12
    third = store.claim("artwork", name)
    assert third.event_id == second.event_id and third.token != second.token
    store.ack(second)
    store.retry(second)
    store.retry(third)
    clock.now = 20
    last = store.claim("artwork", name)
    assert last.event_id == third.event_id and last.attempts == 4
    store.ack(last)
    assert store.claim("catalogue", name) is None
    assert store.claim("artwork", name) is None


def test_stale_memory_transaction_never_overwrites_a_concurrent_commit():
    store = MemoryStore()
    with MemoryWork(store=store) as first, MemoryWork(store=store) as stale:
        kept = Comet(name="kept")
        first.comets.add(kept)
        kept.record(Discovered(kept.name))
        first.commit()

        lost = Comet(name="lost")
        stale.comets.add(lost)
        lost.record(Discovered(lost.name))
        with pytest.raises(RuntimeError, match="stale in-memory transaction"):
            stale.commit()

    with MemoryWork(store=store) as reader:
        assert reader.comets.get(kept.id).name == "kept"
        assert reader.comets.find_one(name="lost") is None
    only = store.claim("catalogue", event_name(Discovered))
    assert only.payload == {"name": "kept"}
    store.ack(only)
    assert store.claim("catalogue", event_name(Discovered)) is None


def test_application_facts_share_the_transaction_with_root_facts(backend):
    store, work, _ = backend
    name = event_name(Discovered)
    with work() as writer:
        writer.record(Discovered("discard"))
        writer.rollback()
        comet = Comet(name="new")
        writer.comets.add(comet)
        comet.record(Discovered("aggregate"))
        writer.record(Discovered("application"))
        assert store.claim("reader", name) is None
        writer.commit()
        writer.commit()
    observed = []
    while delivery := store.claim("reader", name):
        observed.append(delivery.payload["name"])
        store.ack(delivery)
    assert sorted(observed) == ["aggregate", "application"]


def test_outstanding_includes_unclaimed_and_leased_facts_until_ack(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'pending.sqlite'}")
    delivery_metadata.create_all(engine)
    sessions = sessionmaker(engine)
    store = SQLiteEventStore(sessions)
    with sessions.begin() as session:
        store.stage(session, [Discovered("Halley")])
    pending = store.outstanding("catalogue", Discovered)
    with sessions() as session:
        assert len(session.execute(pending).all()) == 1
    held = store.claim("catalogue", event_name(Discovered))
    with sessions() as session:
        assert len(session.execute(pending).all()) == 1
    store.ack(held)
    with sessions() as session:
        assert session.execute(pending).all() == []
        assert len(session.execute(store.outstanding("another", Discovered)).all()) == 1
    engine.dispose()
