import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from cosmic import (
    Command,
    Event,
    MessageBus,
    SqlAlchemyUnitOfWork,
    SQLiteEventStore,
    current_event_id,
    delivery_metadata,
)
from cosmic.delivery import event_name, events, schema_v1
from tests.resources.sqlalchemy_base import Base
from tests.resources.sqlalchemy_models import Comet, CometRepo


@dataclass(frozen=True)
class Discover(Command):
    name: str


@dataclass(frozen=True)
class Discovered(Event):
    event_name = "astronomy.discovered.v1"
    name: str
    observed: date


@dataclass(frozen=True)
class Catalogued(Event):
    name: str


class Work(SqlAlchemyUnitOfWork):
    repos = {"comets": CometRepo}
    comets: CometRepo


def discover(command, work):
    with work:
        comet = Comet(name=command.name)
        comet.record(Discovered(comet.name, date(2026, 1, 1)))
        work.comets.add(comet)
        work.commit()
        return comet.id


@pytest.fixture
def sessions(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'events.sqlite'}")
    Base.metadata.create_all(engine)
    delivery_metadata.create_all(engine)
    yield sessionmaker(engine, expire_on_commit=False)
    engine.dispose()


def test_subscribers_resume_independently_and_drain_follow_on_events(sessions):
    now = [10]
    received, catalogued, errors = [], [], []
    artwork_attempts = []

    def application():
        store = SQLiteEventStore(sessions, clock=lambda: now[0])
        bus = MessageBus(
            on_error=lambda exc, event: errors.append(event), delivery_source=store
        )
        bus.register(Discover, discover)

        async def catalogue(event):
            def write_catalogue():
                work = Work(sessions, publisher=store)
                with work:
                    root = work.comets.find_one(name=event.name)
                    assert root is not None
                    root.record(Catalogued(root.name))
                    work.commit()

            await asyncio.to_thread(write_catalogue)
            received.append(event)

        async def make_artwork(event):
            artwork_attempts.append(current_event_id())
            if len(artwork_attempts) == 1:
                raise RuntimeError("temporarily offline")

        async def observe_catalogue(event):
            catalogued.append(event.name)

        bus.subscribe(Discovered, catalogue, name="catalogue")
        bus.subscribe(Discovered, make_artwork, name="artwork")
        bus.subscribe(Catalogued, observe_catalogue, name="catalogue-log")
        return bus, Work(sessions, publisher=store)

    bus, work = application()
    assert bus.handle(Discover("Halley"), work)
    assert received == [] and artwork_attempts == []
    assert asyncio.run(bus.drain()) == 3
    expected = Discovered("Halley", date(2026, 1, 1))
    assert received == [expected] and errors == [expected]
    assert catalogued == ["Halley"]
    assert asyncio.run(bus.drain()) == 0

    now[0] += 2
    restarted, _ = application()
    assert asyncio.run(restarted.drain()) == 1
    assert artwork_attempts[0] == artwork_attempts[1]
    assert received == [expected] and catalogued == ["Halley"]


def test_failure_staging_event_rolls_back_the_aggregate(sessions):
    with sessions.begin() as session:
        session.connection().exec_driver_sql(
            "CREATE TRIGGER reject_event BEFORE INSERT ON cosmic_events "
            "BEGIN SELECT RAISE(ABORT, 'event write failed'); END"
        )
    store = SQLiteEventStore(sessions)
    work = Work(sessions, publisher=store)
    with pytest.raises(IntegrityError):
        discover(Discover("Halley"), work)
    assert list(work.collect_new_events()) == []
    with sessions() as session:
        assert session.scalar(select(func.count()).select_from(Comet)) == 0
        assert session.scalar(select(func.count()).select_from(events)) == 0


def test_new_subscription_reads_retained_history_despite_another_subscribers_progress(
    sessions,
):
    store = SQLiteEventStore(sessions)
    with sessions.begin() as session:
        store.stage(
            session,
            [
                Discovered("first", date(2026, 1, 1)),
                Catalogued("unrelated"),
                Discovered("later", date(2026, 1, 2)),
            ],
        )
    one, two = [], []
    for name, received in (("first-reader", one), ("added-after-ack", two)):
        bus = MessageBus(delivery_source=store)

        async def receive(event):
            received.append((current_event_id(), event.name))

        bus.subscribe(Discovered, receive, name=name)
        assert asyncio.run(bus.drain(concurrency=1)) == 2
        assert asyncio.run(bus.drain()) == 0
    assert one == two
    assert [name for _, name in two] == ["first", "later"]


def test_migration_v1_is_independent_of_the_current_schema():
    assert set(schema_v1.tables) == {"cosmic_events", "cosmic_deliveries"}
    for table in schema_v1.tables.values():
        assert table is not delivery_metadata.tables[table.name]


def test_concurrent_consumers_claim_distinct_committed_events(sessions):
    store = SQLiteEventStore(sessions)
    for i in range(10):
        discover(Discover(str(i)), Work(sessions, publisher=store))
    with ThreadPoolExecutor(max_workers=5) as workers:
        results = list(
            workers.map(
                lambda _: store.claim("catalogue", event_name(Discovered)), range(10)
            )
        )
    assert (
        len({delivery.event_id for delivery in results if delivery is not None}) == 10
    )
    assert store.claim("catalogue", event_name(Discovered)) is None


def test_idle_polls_seek_past_completed_history_and_skip_the_write_lock(sessions):
    writes = []

    @contextmanager
    def write_scope():
        writes.append(True)
        yield

    store = SQLiteEventStore(sessions, write_scope=write_scope)
    topic = event_name(Discovered)
    discover(Discover("first"), Work(sessions, publisher=store))
    first = store.claim("observe", topic)
    assert first is not None
    store.retry(first)
    discover(Discover("later"), Work(sessions, publisher=store))
    later = store.claim("observe", topic)
    assert later is not None and later.payload["name"] == "later"
    store.ack(later)
    writes.clear()
    assert store.claim("observe", topic) is None
    assert writes == []
    with sessions() as session:
        query = store._due("observe", topic).compile(
            session.get_bind(), compile_kwargs={"literal_binds": True}
        )
        plan = session.connection().exec_driver_sql(f"EXPLAIN QUERY PLAN {query}")
        searches = [row[3] for row in plan if "SEARCH" in row[3]]
    for index in (
        "ix_cosmic_events_name_position",
        "ix_cosmic_progress",
        "ix_cosmic_due",
    ):
        assert any(index in step for step in searches)


def test_live_worker_polls_while_an_unrelated_handler_waits(sessions):
    store = SQLiteEventStore(sessions)
    bus = MessageBus(delivery_source=store)
    entered, completed, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def observe(event):
        if event.name == "first":
            entered.set()
            await release.wait()
        else:
            completed.set()

    bus.subscribe(Discovered, observe, name="observe")

    async def exercise():
        discover(Discover("first"), Work(sessions, publisher=store))
        worker = asyncio.create_task(bus.run(concurrency=2, poll_interval=0.01))
        try:
            async with asyncio.timeout(5):
                await entered.wait()
                discover(Discover("second"), Work(sessions, publisher=store))
                await completed.wait()
        finally:
            release.set()
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker

    asyncio.run(exercise())
