"""In-memory doubles for DB-free service-layer tests.

These belong to the library rather than to each app because a test double whose
semantics drift from the real thing is worse than no double: it makes handler
tests *confidently* wrong. Three divergences that had already appeared in a
hand-written copy of this file, all of which this one closes:

* the fake drained domain events from every object it held, rather than only the
  roots actually touched — so a handler that mutated an aggregate it never loaded
  through a repository looked correct in tests and dropped its events in
  production;
* the fake's `list()` ignored the cursor and always reported "no more pages", so
  no handler test could exercise pagination at all;
* the fake never cleared collected events on re-entry, so a second command
  dispatched on one UoW saw the first one's events.

`RepositoryContractTests` in `contract.py` is what keeps them from drifting again.
"""
from typing import Any, Optional

from cosmic.domain import Context, Event
from cosmic.errors import NotFound
from cosmic.repositories import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, _decode_cursor, _encode_cursor
from cosmic.testing.store import MemoryStore


class FakeRepo:
    """An `AggregateRepository` over a list.

    **It does not evaluate `scope()`.** Predicates are SQLAlchemy expressions and
    there is no way to run them against plain objects. What the fake models is
    the *result* of scoping: put in it exactly what the principal can see. Which
    is why row-level authorization is asserted against the real database, in
    integration tests, and never here.
    """

    def __init__(self, items=None, *, sort: Optional[tuple[str, bool]] = None):
        self.items: list = list(items or [])
        #: (attribute name, descending) — mirrors the real repo's (column, descending).
        self.sort = sort
        self.seen: dict = {}

    # --- scope ---

    def unscoped(self) -> "FakeRepo":
        """Itself: a fake holds only visible rows, so there is nothing to lift.

        Sharing the instance also shares `seen`, which is what the real
        `unscoped()` view does.
        """
        return self

    # --- writes ---

    def track(self, root):
        self.seen[id(root)] = root
        return root

    def add(self, root) -> None:
        self.items.append(root)
        self.track(root)

    def remove(self, root) -> None:
        self.items.remove(root)
        self.track(root)

    # --- reads ---

    def get(self, pk) -> Any:
        try:
            root = next(o for o in self.items if o.id == pk)
        except StopIteration:
            raise NotFound(f"not found: {pk}")
        return self.track(root)

    def find_one(self, **equals) -> Optional[Any]:
        root = next(
            (
                o
                for o in self.items
                if all(getattr(o, name, None) == value for name, value in equals.items())
            ),
            None,
        )
        return self.track(root) if root is not None else None

    def _sort_key(self, root) -> tuple:
        name = self.sort[0] if self.sort else "id"
        return (getattr(root, name), str(root.id))

    def list(
        self, *, limit: int = DEFAULT_PAGE_SIZE, cursor: Optional[str] = None
    ) -> tuple[list, Optional[str]]:
        """Keyset pagination over ``(sort attr, id)``, same as the real repo.

        Shares the real cursor codec, so a cursor is opaque here too and a test
        cannot accidentally pass one the real repository would reject.
        """
        limit = max(1, min(limit, MAX_PAGE_SIZE))
        descending = bool(self.sort and self.sort[1])
        rows = sorted(self.items, key=self._sort_key, reverse=descending)

        if cursor:
            # `str` as the sort type: nothing is re-hydrated, so the comparison
            # happens in the same encoded domain `_comparable` produces.
            anchor = _decode_cursor(cursor, str)
            if descending:
                rows = [r for r in rows if _comparable(self._sort_key(r)) < anchor]
            else:
                rows = [r for r in rows if _comparable(self._sort_key(r)) > anchor]

        has_more = len(rows) > limit
        rows = rows[:limit]
        for root in rows:
            self.track(root)

        next_cursor = None
        if has_more and rows:
            last = rows[-1]
            name = self.sort[0] if self.sort else "id"
            next_cursor = _encode_cursor(getattr(last, name), last.id)
        return rows, next_cursor


def _comparable(key: tuple) -> tuple:
    """Render a sort key the way the cursor round-trip does.

    `_encode_cursor` turns datetimes into ISO strings and `_decode_cursor` is
    told (by the real repo) what type to rebuild. The fake has no column to ask,
    so it compares in the encoded domain — which is order-preserving for ISO
    timestamps and for the string ids used as tiebreakers.
    """
    value, pk = key
    return (value.isoformat() if hasattr(value, "isoformat") else value, pk)


class InMemoryUnitOfWork:
    """A `SqlAlchemyUnitOfWork` without the SQL.

    Declares `repos` the same way, drains events from the same place (roots a
    repository actually touched), and exposes the same `context` /
    `require_principal` / `track` surface, so handlers cannot tell the two apart.
    """

    #: name → optional (sort attribute, descending), mirroring the real repos.
    repos: dict[str, Optional[tuple[str, bool]]] = {}

    def __init__(self, context: Optional[Context] = None, *, store: MemoryStore | None = None, **items):
        self.context = context if context is not None else Context()
        unknown = set(items) - set(self.repos)
        if unknown:
            raise TypeError(f"no such repo(s): {sorted(unknown)}")
        if store is not None and items:
            raise TypeError("seed the shared MemoryStore instead of individual units of work")
        self.store = store if store is not None else MemoryStore(**items)
        self._durable = store is not None
        self._pending: list[Event] = []
        self._tracked: dict[int, Any] = {}
        self.collected_events: list = []
        self.committed = False
        self._open_snapshot()

    def make_repo(self, name: str, items: list) -> FakeRepo:
        """Override to supply a FakeRepo subclass with domain-specific queries."""
        return FakeRepo(items, sort=self.repos[name])

    def _open_snapshot(self):
        self._version, self._rows = self.store._snapshot()
        self._repos = {}
        for name in self.repos:
            repo = self.make_repo(name, self._rows.get(name, []))
            self._repos[name] = repo
            self._rows[name] = repo.items
            setattr(self, name, repo)

    def __enter__(self) -> "InMemoryUnitOfWork":
        self._open_snapshot()
        self.collected_events = []
        self._pending.clear()
        self._tracked = {}
        self.committed = False
        return self

    def __exit__(self, *args) -> None:
        self.rollback()

    def require_principal(self) -> str:
        return self.context.require_principal()

    def record(self, event: Event) -> None:
        """Record an application fact arising outside a single aggregate."""
        self._pending.append(event)

    def track(self, root):
        self._tracked[id(root)] = root
        return root

    def _seen_roots(self) -> list:
        roots: dict[int, Any] = dict(self._tracked)
        for repo in self._repos.values():
            roots.update(repo.seen)
        return list(roots.values())

    def commit(self) -> None:
        """Drain events from touched roots only — exactly as the real UoW does.

        A handler that forgets to `record` an event, or mutates a root it never
        loaded through a repository, has to fail here too or these tests are
        asserting against a more forgiving world than production.
        """
        events = list(self._pending)
        for root in self._seen_roots():
            if hasattr(root, "pull_events"):
                events.extend(root.pull_events())
        self._version = self.store._commit(self._version, self._rows, events if self._durable else ())
        self._pending.clear()
        self.collected_events.extend(events)
        self.committed = True

    def rollback(self) -> None:
        self._pending.clear()
        self._open_snapshot()
        self._tracked.clear()

    def collect_new_events(self):
        events = list(self.collected_events)
        self.collected_events.clear()
        yield from events
