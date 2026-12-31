"""Full Alembic upgrade -> downgrade base -> upgrade head roundtrip tests."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

from datapilot.db.tables import metadata

REPO_ROOT = Path(__file__).resolve().parents[2]


async def _list_public_tables(pg_url: str) -> set[str]:
    engine = create_async_engine(pg_url)
    try:
        async with engine.connect() as conn:
            names = await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_table_names())
            return set(names)
    finally:
        await engine.dispose()


async def test_alembic_full_upgrade_downgrade_head_roundtrip(migrated_pg_url: str) -> None:
    """Every Alembic revision cleanly downgrades to base and re-upgrades to head."""
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", migrated_pg_url)
    expected_tables = set(metadata.tables.keys())

    try:
        command.upgrade(cfg, "head")
        tables_at_head = await _list_public_tables(migrated_pg_url)
        assert expected_tables.issubset(tables_at_head)

        command.downgrade(cfg, "base")
        tables_at_base = await _list_public_tables(migrated_pg_url)
        assert expected_tables.isdisjoint(tables_at_base), (
            f"Tables leaked after downgrade base: {sorted(expected_tables & tables_at_base)}"
        )

        command.upgrade(cfg, "head")
        tables_after_reupgrade = await _list_public_tables(migrated_pg_url)
        assert expected_tables.issubset(tables_after_reupgrade)

        # Smoke-check alembic_version exists and records a single head revision.
        engine = create_async_engine(migrated_pg_url)
        try:
            async with engine.connect() as conn:
                revs = (
                    (await conn.execute(text("SELECT version_num FROM alembic_version")))
                    .scalars()
                    .all()
                )
                assert len(revs) == 1
        finally:
            await engine.dispose()
    finally:
        command.upgrade(cfg, "head")
