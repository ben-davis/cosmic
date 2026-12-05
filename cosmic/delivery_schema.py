"""SQLite delivery schema snapshots for migrations.

A released builder is immutable. For a new revision, add a builder for the new
schema, advance delivery_metadata, and migrate existing tables explicitly.
"""

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
)


def _build_v1() -> MetaData:
    metadata = MetaData()
    Table(
        "cosmic_events",
        metadata,
        Column("position", Integer, primary_key=True),
        Column("id", String, nullable=False, unique=True),
        Column("name", String, nullable=False),
        Column("payload", JSON, nullable=False),
        Index("ix_cosmic_events_name_position", "name", "position"),
        sqlite_autoincrement=True,
    )
    deliveries = Table(
        "cosmic_deliveries",
        metadata,
        Column("subscription", String, primary_key=True),
        Column("event_id", String, ForeignKey("cosmic_events.id"), primary_key=True),
        Column("event_name", String, nullable=False),
        Column("position", Integer, nullable=False),
        Column("token", String),
        Column("attempts", Integer, nullable=False),
        Column("available_at", Float, nullable=False),
        Column("completed", Boolean, nullable=False),
        Index("ix_cosmic_progress", "subscription", "event_name", "position"),
    )
    Index(
        "ix_cosmic_due",
        deliveries.c.subscription,
        deliveries.c.event_name,
        deliveries.c.available_at,
        deliveries.c.position,
        sqlite_where=deliveries.c.completed.is_(False),
    )

    return metadata


schema_v1 = _build_v1()
# A runtime change (e.g. registering a new table) cannot mutate historical DDL.
delivery_metadata = _build_v1()
