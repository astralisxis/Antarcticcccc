"""Async database resources; schema changes are always explicit Alembic migrations."""

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from packages.core.config import Settings

CURRENT_SCHEMA_REVISION = "0002_customer_auth"


class SchemaNotReady(RuntimeError):
    pass


class Database:
    def __init__(self, settings: Settings):
        self.engine = create_async_engine(settings.database_url, pool_pre_ping=True, echo=False)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        if self.engine.dialect.name == "sqlite":
            @event.listens_for(self.engine.sync_engine, "connect")
            def enable_foreign_keys(connection, _):
                # sqlite's legacy transaction mode does not BEGIN before SAVEPOINT.
                # Explicit BEGIN keeps nested auth-identity inserts inside caller rollback.
                connection.isolation_level = None
                connection.execute("PRAGMA foreign_keys=ON")

            @event.listens_for(self.engine.sync_engine, "begin")
            def begin_transaction(connection):
                connection.exec_driver_sql("BEGIN")

    async def ping(self) -> None:
        async with self.engine.connect() as connection:
            await connection.execute(text("SELECT 1"))

    async def check_schema(self) -> None:
        try:
            async with self.engine.connect() as connection:
                versions = (await connection.execute(text("SELECT version_num FROM alembic_version"))).scalars().all()
                if versions != [CURRENT_SCHEMA_REVISION]:
                    raise SchemaNotReady("Database migrations are not current; run python run.py --migrate")
                # Check essential runtime state as well as the revision marker.
                result = await connection.execute(text("SELECT id FROM runtime_state WHERE id = 1"))
                if result.scalar_one_or_none() != 1:
                    raise SchemaNotReady("Runtime state is missing; database requires repair")
        except SchemaNotReady:
            raise
        except Exception as exc:
            raise SchemaNotReady("Database schema is unavailable; run python run.py --migrate") from exc

    async def close(self) -> None:
        await self.engine.dispose()
