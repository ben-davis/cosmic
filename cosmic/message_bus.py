import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable
from itertools import cycle
from typing import Any, Callable, Optional

from cosmic.delivery import (
    Delivery,
    DeliverySource,
    _delivery_id,
    event_codec,
    event_name,
)
from cosmic.domain import Command, Event

logger = logging.getLogger(__name__)


class MessageBus:
    """App-level dispatch table for commands and events.

    The bus is a singleton (one per app) holding the message→handler map.
    The per-request execution context (the UnitOfWork) is passed at dispatch:
    ``bus.handle(command, uow)``. Command handlers are ``(command, uow)``; after a
    command runs, the bus drains that uow's new domain events and dispatches them
    to event handlers / projectors (registered as ``(event)`` with their own deps
    bound at bootstrap).

    Event handlers fail *soft* — one broken subscriber must not undo a command
    that already committed. That also makes it easy for a permanently broken
    handler to go unnoticed, so pass `on_error` to escalate (alerting, a failing
    test) rather than relying on someone reading the logs.
    """

    def __init__(
        self,
        on_error: Optional[Callable[[BaseException, Any], None]] = None,
        *,
        delivery_source: DeliverySource | None = None,
    ):
        self._command_handlers: dict[type, Callable[..., Any]] = {}
        self._event_handlers: dict[type, list[Callable[..., Any]]] = defaultdict(list)
        self._on_error = on_error
        self.delivery_source = delivery_source
        self._subscriptions: dict[
            str, tuple[type[Event], Callable[[Any], Awaitable[None]]]
        ] = {}

    def register(self, message_type: type, handler: Callable[..., Any]) -> None:
        if issubclass(message_type, Command):
            self._command_handlers[message_type] = handler
        elif issubclass(message_type, Event):
            self._event_handlers[message_type].append(handler)
        else:
            raise ValueError(f"{message_type} is not a Command or Event subclass")

    def subscribe(
        self,
        message_type: type[Event],
        handler: Callable[[Any], Awaitable[None]],
        *,
        name: str,
    ) -> None:
        """Register a durable subscriber. Its name identifies progress across restarts."""
        if not issubclass(message_type, Event):
            raise TypeError("Durable subscriptions require an Event type")
        if self.delivery_source is None:
            raise ValueError("Durable subscriptions require a delivery_source")
        if not name or name in self._subscriptions:
            raise ValueError(f"Subscription name must be nonempty and unique: {name!r}")
        self._subscriptions[name] = message_type, handler

    async def drain(self, *, concurrency: int = 8) -> int:
        """Run ready deliveries, including follow-on events, and return the attempt count."""
        return await self._consume(concurrency, poll_interval=None)

    async def run(self, *, concurrency: int = 8, poll_interval: float = 1) -> None:
        """Serve subscriptions until cancelled. Reconnect after transient storage failures."""
        if poll_interval <= 0 or concurrency <= 0 or self.delivery_source is None:
            raise ValueError(
                "run requires a delivery_source, positive poll_interval and concurrency"
            )
        while True:
            try:
                await self._consume(concurrency, poll_interval=poll_interval)
            except Exception as exc:
                logger.exception("Durable delivery source failed")
                self._report(exc, None)
                await asyncio.sleep(poll_interval)

    async def _consume(self, concurrency: int, poll_interval: float | None) -> int:
        store = self.delivery_source
        if store is None or concurrency < 1:
            raise ValueError(
                "Durable delivery requires a delivery_source and positive concurrency"
            )
        order = cycle(self._subscriptions.items())
        active = set()
        attempts = 0
        async with asyncio.TaskGroup() as tasks:
            while True:
                misses = 0
                while len(active) < concurrency and misses < len(self._subscriptions):
                    name, (message_type, handler) = next(order)
                    delivery = await asyncio.to_thread(
                        store.claim, name, event_name(message_type)
                    )
                    if delivery is None:
                        misses += 1
                        continue
                    misses = 0
                    attempts += 1
                    active.add(
                        tasks.create_task(
                            self._process(store, message_type, handler, delivery)
                        )
                    )

                if active:
                    # Keep looking for new arrivals when a slow handler occupies
                    # only part of a live worker's capacity.
                    _, active = await asyncio.wait(
                        active,
                        return_when=asyncio.FIRST_COMPLETED,
                        timeout=poll_interval if len(active) < concurrency else None,
                    )
                elif poll_interval is None:
                    return attempts
                else:
                    await asyncio.sleep(poll_interval)

    async def _process(self, store, message_type, handler, delivery: Delivery) -> None:
        token = _delivery_id.set(delivery.event_id)
        event = None
        try:
            event = event_codec(message_type).validate_python(delivery.payload)
            await handler(event)
        except Exception as exc:
            logger.exception(
                "Delivery %s to %s failed", delivery.event_id, delivery.subscription
            )
            self._report(exc, event if event is not None else delivery)
            await asyncio.to_thread(store.retry, delivery)
        else:
            await asyncio.to_thread(store.ack, delivery)
        finally:
            _delivery_id.reset(token)

    def handle(self, message, uow=None):
        """Dispatch a command (with its UoW) or an event, draining domain events.

        Returns the result of the message it was *called* with, never that of a
        follow-on command drained from the queue: the caller asked for one thing
        and has no way to know what else the queue picked up on the way.
        """
        queue = [message]
        result = None

        while queue:
            msg = queue.pop(0)
            if isinstance(msg, Command):
                returned = self._handle_command(msg, uow, queue)
                if msg is message:
                    result = returned
            elif isinstance(msg, Event):
                self._handle_event(msg, queue)

        return result

    def _handle_command(self, cmd: Command, uow, queue: list):
        handler = self._command_handlers.get(type(cmd))
        if handler is None:
            raise ValueError(f"No handler registered for command {type(cmd).__name__}")

        result = handler(cmd, uow) if uow is not None else handler(cmd)
        if uow is not None:
            queue.extend(uow.collect_new_events())
        return result

    def _handle_event(self, event: Event, queue: list):
        for handler in self._event_handlers.get(type(event), []):
            try:
                handler(event)
            except Exception as exc:
                logger.exception(
                    "Event handler %s failed for %s", handler, type(event).__name__
                )
                self._report(exc, event)

    def _report(self, exc: BaseException, event: Any) -> None:
        """Escalate a failed event handler. A broken `on_error` must not mask it."""
        if self._on_error is None:
            return
        try:
            self._on_error(exc, event)
        except Exception:
            logger.exception("MessageBus on_error hook itself failed")
