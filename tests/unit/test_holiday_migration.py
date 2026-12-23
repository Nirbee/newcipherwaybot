"""holidays.duration_days / text migration (a4d7c2e9b6f3) on a throwaway sqlite: the rows the
owner already has stay as they are, with one-day offers and the default text."""

from __future__ import annotations

import importlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_upgrade_and_downgrade() -> None:
    migration = importlib.import_module(
        "src.infrastructure.database.migrations.versions.a4d7c2e9b6f3_holiday_duration_text"
    )
    assert migration.down_revision == "c3a8e5f1d7b2"
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE holidays (id INTEGER PRIMARY KEY, value INTEGER)")
        conn.exec_driver_sql("INSERT INTO holidays (id, value) VALUES (11, 20)")
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        row = conn.exec_driver_sql("SELECT value, duration_days, text FROM holidays").one()
        assert tuple(row) == (20, 1, None)
        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
        assert {c["name"] for c in sa.inspect(conn).get_columns("holidays")} == {"id", "value"}
