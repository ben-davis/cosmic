# Publish an article and update its search index

An article owns the decision to publish. Its search index catches up asynchronously.
The HTTP adapter submits a command and gets the article ID back as soon as the
article and its event have committed.

## Model and handlers

```python
from dataclasses import dataclass
from functools import partial
from uuid import uuid4

from sqlalchemy.orm import DeclarativeBase, Mapped, MappedAsDataclass, mapped_column

from cosmic import AggregateRoot, Command, Event, MessageBus


class Base(MappedAsDataclass, DeclarativeBase, kw_only=True):
    pass


@dataclass(frozen=True)
class ArticlePublished(Event):
    event_name = "articles.published.v1"
    article_id: str
    title: str


class Article(AggregateRoot, Base):
    __tablename__ = "article"

    id: Mapped[str] = mapped_column(primary_key=True, default_factory=lambda: str(uuid4()))
    title: Mapped[str]

    @classmethod
    def publish(cls, title):
        article = cls(title=title)
        article.record(ArticlePublished(article.id, article.title))
        return article


@dataclass(frozen=True)
class PublishArticle(Command):
    title: str


def publish_article(command, uow):
    with uow:
        article = Article.publish(command.title)
        uow.articles.add(article)
        uow.commit()
        return article.id


async def index_article(event, *, search):
    await search.upsert(event.article_id, event.title)


def build_bus(store, search):
    bus = MessageBus(delivery_source=store)
    bus.register(PublishArticle, publish_article)
    bus.subscribe(ArticlePublished, partial(index_article, search=search),
                  name="search.index-published-article")
    return bus
```

The subscription name identifies the indexer's progress across deployments.
Delivery can repeat if the process exits between indexing and acknowledgment.
Upserting by article ID makes repeating this update safe. A provider with
idempotency support can also use `cosmic.current_event_id()` inside its handler.

## Run the application flow in memory

```python
import asyncio

from cosmic.testing import InMemoryUnitOfWork, MemoryStore


class MemoryWork(InMemoryUnitOfWork):
    repos = {"articles": None}


class MemorySearch:
    def __init__(self):
        self.documents = {}

    async def upsert(self, article_id, title):
        self.documents[article_id] = title


def test_publish():
    store = MemoryStore()
    search = MemorySearch()
    bus = build_bus(store, search)
    article_id = bus.handle(PublishArticle("The night sky"), MemoryWork(store=store))

    with MemoryWork(store=store) as reader:
        assert reader.articles.get(article_id).title == "The night sky"
    assert search.documents == {}

    asyncio.run(bus.drain())
    assert search.documents == {article_id: "The night sky"}
    assert asyncio.run(bus.drain()) == 0
```

A test supplies the same store to every new unit of work and the bus. `drain()`
processes currently ready deliveries. Use `MemoryStore(clock=...)` and advance
the clock in a retry test.

## Wire SQLite

```python
from sqlalchemy.orm import sessionmaker

from cosmic import AggregateRepository, SQLiteEventStore, SqlAlchemyUnitOfWork
from cosmic.delivery import schema_v1


class ArticleRepo(AggregateRepository):
    Db = Article


class SqlWork(SqlAlchemyUnitOfWork):
    repos = {"articles": ArticleRepo}


def sqlite_application(engine, search):
    sessions = sessionmaker(engine, expire_on_commit=False)
    store = SQLiteEventStore(sessions)
    return build_bus(store, search), partial(SqlWork, sessions, publisher=store)
```

Create the business tables (`Base.metadata`) and Cosmic tables
(`schema_v1`) in the database migration. Point the producer and consumer
at the same SQLite database. The producer calls `bus.handle(command, new_uow())`;
the consumer runs `await bus.run()` in its event loop. The production setup
uses the same aggregate, command handler, indexer, and subscription declaration
as the test.
