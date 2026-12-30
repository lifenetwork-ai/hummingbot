import logging
import os
from enum import Enum
from os.path import join
from typing import TYPE_CHECKING, Optional

from sqlalchemy import MetaData, create_engine, event, inspect, text
from sqlalchemy.engine.base import Engine
from sqlalchemy.orm import Query, Session, sessionmaker

from hummingbot import data_path
from hummingbot.logger.logger import HummingbotLogger
from hummingbot.model import get_declarative_base
from hummingbot.model.funding_payment import ScopedFundingPayment
from hummingbot.model.metadata import Metadata as LocalMetadata
from hummingbot.model.transaction_base import TransactionBase

if TYPE_CHECKING:
    from hummingbot.client.config.config_helpers import ClientConfigAdapter


class SQLConnectionType(Enum):
    TRADE_FILLS = 1


class SQLConnectionManager(TransactionBase):
    _scm_logger: Optional[HummingbotLogger] = None
    _scm_trade_fills_instance: Optional["SQLConnectionManager"] = None
    _postgres_engine: Optional[Engine] = None
    _postgres_migrations_pending = False

    @classmethod
    def initialize_postgres(cls, settings, *, allow_migration_standby=False) -> Engine:
        """Service-start gate; call before connector/application bootstrap."""
        from hummingbot.model.db_migration.postgres.connection import create_postgres_engine
        from hummingbot.model.db_migration.postgres.runner import bootstrap_postgres
        engine = create_postgres_engine(settings)
        try:
            complete = bootstrap_postgres(engine, auto_migrate=settings.enable_auto_migration,
                                          allow_standby=allow_migration_standby,
                                          require_reporting=settings.reporting_mode != "legacy")
        except BaseException:
            engine.dispose()
            raise
        if cls._postgres_engine is not None:
            cls._postgres_engine.dispose()
        cls._postgres_engine = engine
        cls._postgres_migrations_pending = complete is False
        cls._scm_trade_fills_instance = None
        return engine

    LOCAL_DB_VERSION_KEY = "local_db_version"
    LOCAL_DB_VERSION_VALUE = "20230516"

    @classmethod
    def logger(cls) -> HummingbotLogger:
        if cls._scm_logger is None:
            cls._scm_logger = logging.getLogger(__name__)
        return cls._scm_logger

    @classmethod
    def get_declarative_base(cls):
        return get_declarative_base()

    @classmethod
    def get_trade_fills_instance(
        cls, client_config_map: "ClientConfigAdapter", db_name: Optional[str] = None
    ) -> "SQLConnectionManager":
        if cls._scm_trade_fills_instance is None:
            cls._scm_trade_fills_instance = SQLConnectionManager(
                client_config_map, SQLConnectionType.TRADE_FILLS, db_name=db_name
            )
        elif cls._scm_trade_fills_instance.db_path is not None and cls.create_db_path(db_name=db_name) != cls._scm_trade_fills_instance.db_path:
            cls._scm_trade_fills_instance = SQLConnectionManager(
                client_config_map, SQLConnectionType.TRADE_FILLS, db_name=db_name
            )
        return cls._scm_trade_fills_instance

    @classmethod
    def create_db_path(cls, db_path: Optional[str] = None, db_name: Optional[str] = None) -> str:
        if db_path is not None:
            return db_path
        if db_name is not None:
            return join(data_path(), f"{db_name}.sqlite")
        else:
            return join(data_path(), "hummingbot_trades.sqlite")

    def __init__(self,
                 client_config_map: "ClientConfigAdapter",
                 connection_type: SQLConnectionType,
                 db_path: Optional[str] = None,
                 db_name: Optional[str] = None,
                 called_from_migrator = False):
        from hummingbot.client.config.runtime_config import (
            RuntimeConfigurationError,
            RuntimeSettings,
            postgres_requested,
        )

        requested = postgres_requested()
        if self._postgres_engine is not None and os.environ.get("STORAGE_BACKEND", "").strip().lower() == "file":
            raise RuntimeConfigurationError("STORAGE_BACKEND cannot change after PostgreSQL initialization; restart the process.")
        use_postgres = self._postgres_engine is not None or requested
        self.db_path = None if use_postgres else self.create_db_path(db_path, db_name)

        if connection_type is SQLConnectionType.TRADE_FILLS:
            self._metadata: MetaData = self.get_declarative_base().metadata
            if use_postgres:
                self._engine = self._postgres_engine or self.initialize_postgres(RuntimeSettings.from_environment())
            else:
                # Transitional legacy path for existing local/unit tooling. The PG path
                # never computes a file path, invokes ORM DDL or removes constraints.
                self._engine = create_engine(client_config_map.db_mode.get_url(self.db_path))
                if self._engine.dialect.name != "sqlite":
                    raise ValueError("Configure PostgreSQL through DATABASE_URL; legacy DB modes are unsupported.")
                self._ensure_nullable_file_cleanup_columns()
                self._metadata.create_all(self._engine)
                ScopedFundingPayment.metadata.create_all(self._engine)
                self._ensure_file_funding_recheck_column()

        self._session_cls = sessionmaker(bind=self._engine)
        self.persistence_healthy = True
        if use_postgres:
            # PubSub logs listener exceptions. Latch persistence failure independently
            # so a service send gate cannot miss a recorder/commit exception.
            # Only a proven prewrite ownership-lock rollback is exempt.
            event.listen(self._session_cls, "after_soft_rollback", self._record_rollback)
            event.listen(self._session_cls, "before_flush", self._fence_flush)
            event.listen(self._session_cls, "do_orm_execute", self._fence_bulk_write)

        if not use_postgres and connection_type is SQLConnectionType.TRADE_FILLS and (not called_from_migrator):
            self.check_and_migrate_db(client_config_map)

    @property
    def engine(self) -> Engine:
        return self._engine

    def _ensure_nullable_file_cleanup_columns(self):
        # Preserve canonical file databases created by this fork before the new
        # optional Order fields. PostgreSQL exclusively uses its SQL migrations.
        inspector = inspect(self._engine)
        if inspector.has_table("orders"):
            present = {column["name"] for column in inspector.get_columns("orders")}
            with self._engine.begin() as connection:
                for name, kind in (("cleanup_operation_id", "TEXT"), ("cleanup_scope", "JSON")):
                    if name not in present:
                        connection.execute(text(f'ALTER TABLE orders ADD COLUMN {name} {kind}'))
                if 'position_applied' not in present:
                    connection.execute(text('ALTER TABLE orders ADD COLUMN position_applied BOOLEAN NOT NULL DEFAULT false'))

    def _ensure_file_funding_recheck_column(self):
        table = "scoped_funding_archive"
        if any(column["name"] == "recheck_after_ms" for column in inspect(self._engine).get_columns(table)):
            return
        with self._engine.begin() as connection:
            connection.execute(text("BEGIN IMMEDIATE"))
            # Another process may have upgraded the same file while we waited for the writer.
            if not any(column["name"] == "recheck_after_ms" for column in inspect(connection).get_columns(table)):
                connection.execute(text("ALTER TABLE scoped_funding_archive ADD COLUMN recheck_after_ms BIGINT"))

    def get_new_session(self) -> Session:
        return self._session_cls()

    def _record_rollback(self, session, previous_transaction) -> None:
        from hummingbot.model.intent_admission import confirm_prewrite_rollback
        if confirm_prewrite_rollback(session, previous_transaction):
            return
        self.persistence_healthy = False

    def order_intent_transaction(self, order_id, *, worker_owner=None):
        from hummingbot.model.intent_admission import order_intent_transaction
        return order_intent_transaction(self, order_id, worker_owner=worker_owner)

    def assert_persistence_healthy(self) -> None:
        if not self.persistence_healthy:
            raise RuntimeError("Persistence failed; ownership and exchange reconciliation are required before new orders.")

    def _fence_flush(self, session, flush_context, instances):
        self._fence_write(session)

    def _fence_write(self, session):
        from hummingbot.core.order_submission_guard import fence_session
        self.assert_persistence_healthy()
        deferred_owner = session.info.pop("recorder_prewrite_owner", None)
        if deferred_owner is not None:
            from hummingbot.model.intent_admission import capture_prewrite_lock_failure

            # The first flush or bulk write asks for the original fence
            # without making the reporting loop wait for a conflicting row.
            with capture_prewrite_lock_failure(session):
                deferred_owner.fence_session(session, nowait=True)
            return
        recorder_owner = session.info.get("worker_order_owner")
        if recorder_owner is None:
            fence_session(session)
        elif session.info.get("ownership_fenced_transaction") is not session.get_transaction():
            from hummingbot.model.intent_admission import capture_prewrite_lock_failure

            # The first flush or bulk write is still before any SQL mutation.
            # Acquire the row and verify the physical owner in one statement.
            # The worker holds that row until commit and verifies the physical
            # owner again after the final flush, before committing.
            with capture_prewrite_lock_failure(session):
                recorder_owner.fence_recorder_session(session, nowait=True)

    def _fence_bulk_write(self, execute_state):
        if execute_state.is_update or execute_state.is_delete or getattr(execute_state, "is_insert", False):
            self._fence_write(execute_state.session)

    def get_local_db_version(self, session: Session):
        query: Query = (session.query(LocalMetadata)
                        .filter(LocalMetadata.key == self.LOCAL_DB_VERSION_KEY))
        result: Optional[LocalMetadata] = query.one_or_none()
        return result

    def check_and_migrate_db(self, client_config_map: "ClientConfigAdapter"):
        from hummingbot.model.db_migration.migrator import Migrator
        with self.get_new_session() as session:
            with session.begin():
                local_db_version = self.get_local_db_version(session=session)
                if local_db_version is None:
                    version_info: LocalMetadata = LocalMetadata(key=self.LOCAL_DB_VERSION_KEY,
                                                                value=self.LOCAL_DB_VERSION_VALUE)
                    session.add(version_info)
                    session.commit()
                else:
                    # There's no past db version to upgrade from at this moment. So we'll just update the version value
                    # if needed.
                    if local_db_version.value < self.LOCAL_DB_VERSION_VALUE:
                        was_migration_successful = Migrator().migrate_db_to_version(
                            client_config_map, self, int(local_db_version.value), int(self.LOCAL_DB_VERSION_VALUE)
                        )
                        if was_migration_successful:
                            # Cannot use variable local_db_version because reference is not valid
                            # since Migrator changed it
                            self.get_local_db_version(session=session).value = self.LOCAL_DB_VERSION_VALUE
