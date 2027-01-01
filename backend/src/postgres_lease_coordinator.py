"""Implementación PostgreSQL de `LeaseCoordinator` con fencing tokens monotónicos (Fase 3.5F).

Utiliza PostgreSQL como autoridad única para:
- Propiedad exclusiva de leases (`job_leases`, `PRIMARY KEY (job_id)`).
- Expiración y renovación basadas en el reloj del servidor PostgreSQL (`NOW()`).
- Emisión atómica y estrictamente monotónica de `fencing_token` (`job_fencing_counters`).
- Serialización mediante `SELECT ... FOR UPDATE` con orden consistente de bloqueos
  (`job_fencing_counters` -> `job_leases`) para evitar deadlocks.
- Cero fallback silencioso a SQLite cuando PostgreSQL esté configurado y no disponible.
"""

from __future__ import annotations

import datetime as dt
import os
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from src.lease_coordinator import (
    FencingToken,
    Lease,
    LeaseAcquisitionResult,
    LeaseCoordinator,
    SqliteLeaseCoordinator,
)
from src.postgres_state_repository import (
    PostgresConfig,
    PostgresConnectionManager,
    _RETRYABLE_PG_SQLSTATES,
    _sanitize_pg_message,
    _ts_to_epoch,
)
from src.state_repository import (
    StateRepositoryConfigurationError,
    StateRepositoryUnavailableError,
)


class PostgresLeaseCoordinator(LeaseCoordinator):
    """Coordinador de leases distribuido sobre PostgreSQL (DB-API 2.0 / psycopg / psycopg2)."""

    DEFAULT_TTL_SEC: float = 120.0

    def __init__(
        self,
        config: PostgresConfig,
        *,
        default_ttl_sec: float = DEFAULT_TTL_SEC,
        connection_factory: Callable[[], Any] | None = None,
        connection_manager: PostgresConnectionManager | None = None,
    ) -> None:
        self.config = config.validated()
        self.default_ttl_sec = max(0.05, float(default_ttl_sec))
        self._conn_factory = connection_factory
        parsed = urlparse(self.config.dsn)
        self._secrets_mask = tuple(
            s for s in (self.config.credential_pepper, parsed.password or "", self.config.dsn) if s
        )
        self._owns_conn_manager = connection_manager is None
        self._conn_manager = connection_manager or PostgresConnectionManager(
            self._open_connection,
            max_size=self.config.pool_max,
            acquire_timeout_sec=self.config.pool_acquire_timeout_sec,
            max_idle_sec=self.config.pool_max_idle_sec,
            reuse_idle=(connection_factory is None),
        )
        self.metrics: dict[str, int] = {
            "tx_commits": 0,
            "tx_rollbacks": 0,
            "tx_retries": 0,
        }

    def close(self) -> None:
        if self._owns_conn_manager:
            self._conn_manager.close()

    def connection_stats(self) -> dict[str, Any]:
        return self._conn_manager.stats()

    def _open_connection(self) -> Any:
        if self._conn_factory is not None:
            try:
                return self._conn_factory()
            except Exception as exc:
                raise StateRepositoryUnavailableError(
                    f"No se pudo abrir conexión PostgreSQL para leases: {_sanitize_pg_message(str(exc), self._secrets_mask)}"
                ) from exc

        try:
            import psycopg  # type: ignore[import-not-found]

            return psycopg.connect(
                self.config.dsn,
                connect_timeout=self.config.connect_timeout_sec,
                autocommit=False,
            )
        except ImportError:
            pass
        try:
            import psycopg2  # type: ignore[import-not-found]

            conn = psycopg2.connect(
                self.config.dsn,
                connect_timeout=self.config.connect_timeout_sec,
            )
            conn.autocommit = False
            return conn
        except ImportError as exc:
            raise StateRepositoryConfigurationError(
                "Se requiere 'psycopg' o 'psycopg2' instalado para PostgresLeaseCoordinator."
            ) from exc
        except Exception as exc:
            raise StateRepositoryUnavailableError(
                f"No se pudo conectar con PostgreSQL para leases: {_sanitize_pg_message(str(exc), self._secrets_mask)}"
            ) from exc

    @staticmethod
    def _extract_sqlstate(exc: Exception) -> str:
        return str(getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None) or "")

    def _run_tx(self, fn: Callable[[Any], Any]) -> Any:
        attempt = 0
        while True:
            try:
                with self._conn_manager.connection() as conn:
                    try:
                        cur = conn.cursor()
                        try:
                            try:
                                cur.execute(f"SET LOCAL statement_timeout = {int(self.config.statement_timeout_ms)}")
                            except Exception:
                                pass
                            result = fn(cur)
                        finally:
                            close_cur = getattr(cur, "close", None)
                            if callable(close_cur):
                                close_cur()
                        conn.commit()
                        self.metrics["tx_commits"] += 1
                        return result
                    except Exception:
                        try:
                            conn.rollback()
                            self.metrics["tx_rollbacks"] += 1
                        except Exception:
                            pass
                        raise
            except (ValueError, StateRepositoryConfigurationError, StateRepositoryUnavailableError):
                raise
            except Exception as exc:
                sqlstate = self._extract_sqlstate(exc)
                if sqlstate in _RETRYABLE_PG_SQLSTATES and attempt < self.config.max_tx_retries:
                    attempt += 1
                    self.metrics["tx_retries"] += 1
                    time.sleep(0.02 * attempt)
                    continue
                raise StateRepositoryUnavailableError(
                    f"Error transaccional en PostgresLeaseCoordinator (sqlstate={sqlstate or 'N/A'}): "
                    f"{_sanitize_pg_message(str(exc), self._secrets_mask)}"
                ) from exc

    @staticmethod
    def _resolve_now_expr(cur: Any, now_ts: float | None) -> dt.datetime:
        """Obtiene el instante autoritativo desde el servidor PostgreSQL (`NOW()`) salvo inyección explícita en test."""
        if now_ts is not None:
            return dt.datetime.fromtimestamp(float(now_ts), tz=dt.timezone.utc)
        cur.execute("SELECT NOW()")
        val = cur.fetchone()[0]
        if isinstance(val, dt.datetime):
            return val
        return dt.datetime.fromtimestamp(float(val), tz=dt.timezone.utc)

    @staticmethod
    def _row_to_lease(row: tuple[Any, ...]) -> Lease:
        return Lease(
            job_id=str(row[0]),
            worker_id=str(row[1]),
            lease_id=str(row[2]),
            fencing_token=int(row[3]),
            acquired_at=_ts_to_epoch(row[4]),
            heartbeat_at=_ts_to_epoch(row[5]),
            expires_at=_ts_to_epoch(row[6]),
        )

    def acquire(
        self,
        job_id: str,
        worker_id: str,
        *,
        ttl_sec: float | None = None,
        now_ts: float | None = None,
    ) -> LeaseAcquisitionResult:
        if not job_id or not worker_id:
            return LeaseAcquisitionResult(acquired=False, rejection_reason="invalid_arguments")
        ttl = max(0.05, float(ttl_sec)) if ttl_sec is not None else self.default_ttl_sec

        def _op(cur: Any) -> LeaseAcquisitionResult:
            # Orden fijo de bloqueo: 1) job_fencing_counters, 2) job_leases
            cur.execute(
                "INSERT INTO job_fencing_counters (job_id, fencing_token, created_at, updated_at) "
                "VALUES (%s, 0, NOW(), NOW()) ON CONFLICT (job_id) DO NOTHING",
                (job_id,),
            )
            cur.execute(
                "SELECT fencing_token FROM job_fencing_counters WHERE job_id = %s FOR UPDATE",
                (job_id,),
            )
            cur_token = int(cur.fetchone()[0])

            now_dt = self._resolve_now_expr(cur, now_ts)
            cur.execute(
                "SELECT job_id, worker_id, lease_id, fencing_token, acquired_at, heartbeat_at, expires_at "
                "FROM job_leases WHERE job_id = %s FOR UPDATE",
                (job_id,),
            )
            row = cur.fetchone()
            if row is not None and now_dt.timestamp() < _ts_to_epoch(row[6]):
                reason = (
                    "lease_already_active_same_worker"
                    if str(row[1]) == worker_id
                    else "lease_held_by_other_worker"
                )
                return LeaseAcquisitionResult(acquired=False, lease=None, rejection_reason=reason)

            next_token = cur_token + 1
            lease_id = uuid.uuid4().hex
            expires_dt = now_dt + dt.timedelta(seconds=ttl)

            cur.execute(
                "UPDATE job_fencing_counters SET fencing_token = %s, updated_at = NOW() WHERE job_id = %s",
                (next_token, job_id),
            )
            cur.execute(
                """
                INSERT INTO job_leases (job_id, worker_id, lease_id, fencing_token, acquired_at, heartbeat_at, expires_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (job_id) DO UPDATE SET
                    worker_id = EXCLUDED.worker_id,
                    lease_id = EXCLUDED.lease_id,
                    fencing_token = EXCLUDED.fencing_token,
                    acquired_at = EXCLUDED.acquired_at,
                    heartbeat_at = EXCLUDED.heartbeat_at,
                    expires_at = EXCLUDED.expires_at
                """,
                (job_id, worker_id, lease_id, next_token, now_dt, now_dt, expires_dt),
            )
            lease = Lease(
                job_id=job_id,
                worker_id=worker_id,
                lease_id=lease_id,
                fencing_token=next_token,
                acquired_at=now_dt.timestamp(),
                heartbeat_at=now_dt.timestamp(),
                expires_at=expires_dt.timestamp(),
            )
            return LeaseAcquisitionResult(acquired=True, lease=lease, rejection_reason=None)

        return self._run_tx(_op)

    def renew(
        self,
        job_id: str,
        worker_id: str,
        lease_id: str,
        fencing_token: FencingToken,
        *,
        ttl_sec: float | None = None,
        now_ts: float | None = None,
    ) -> LeaseAcquisitionResult:
        ttl = max(0.05, float(ttl_sec)) if ttl_sec is not None else self.default_ttl_sec

        def _op(cur: Any) -> LeaseAcquisitionResult:
            cur.execute(
                "SELECT fencing_token FROM job_fencing_counters WHERE job_id = %s FOR UPDATE",
                (job_id,),
            )
            if cur.fetchone() is None:
                return LeaseAcquisitionResult(acquired=False, rejection_reason="lease_not_found")

            now_dt = self._resolve_now_expr(cur, now_ts)
            cur.execute(
                "SELECT job_id, worker_id, lease_id, fencing_token, acquired_at, heartbeat_at, expires_at "
                "FROM job_leases WHERE job_id = %s FOR UPDATE",
                (job_id,),
            )
            row = cur.fetchone()
            if row is None:
                return LeaseAcquisitionResult(acquired=False, rejection_reason="lease_not_found")
            if now_dt.timestamp() >= _ts_to_epoch(row[6]):
                return LeaseAcquisitionResult(acquired=False, rejection_reason="lease_expired")
            if str(row[1]) != worker_id:
                return LeaseAcquisitionResult(acquired=False, rejection_reason="worker_id_mismatch")
            if str(row[2]) != lease_id:
                return LeaseAcquisitionResult(acquired=False, rejection_reason="lease_id_mismatch")
            if int(row[3]) != fencing_token:
                return LeaseAcquisitionResult(acquired=False, rejection_reason="fencing_token_mismatch")

            new_expires = now_dt + dt.timedelta(seconds=ttl)
            cur.execute(
                "UPDATE job_leases SET heartbeat_at = %s, expires_at = %s "
                "WHERE job_id = %s AND worker_id = %s AND lease_id = %s AND fencing_token = %s",
                (now_dt, new_expires, job_id, worker_id, lease_id, fencing_token),
            )
            renewed = Lease(
                job_id=job_id,
                worker_id=worker_id,
                lease_id=lease_id,
                fencing_token=fencing_token,
                acquired_at=_ts_to_epoch(row[4]),
                heartbeat_at=now_dt.timestamp(),
                expires_at=new_expires.timestamp(),
            )
            return LeaseAcquisitionResult(acquired=True, lease=renewed, rejection_reason=None)

        return self._run_tx(_op)

    def release(
        self,
        job_id: str,
        worker_id: str,
        lease_id: str,
        fencing_token: FencingToken,
    ) -> bool:
        def _op(cur: Any) -> bool:
            cur.execute(
                "SELECT fencing_token FROM job_fencing_counters WHERE job_id = %s FOR UPDATE",
                (job_id,),
            )
            if cur.fetchone() is None:
                return False
            # Jamás elimina ni reinicia job_fencing_counters
            cur.execute(
                "DELETE FROM job_leases WHERE job_id = %s AND worker_id = %s AND lease_id = %s AND fencing_token = %s",
                (job_id, worker_id, lease_id, fencing_token),
            )
            return int(getattr(cur, "rowcount", 0)) > 0

        return bool(self._run_tx(_op))

    def validate(
        self,
        job_id: str,
        worker_id: str,
        lease_id: str,
        fencing_token: FencingToken,
        *,
        now_ts: float | None = None,
    ) -> bool:
        def _op(cur: Any) -> bool:
            now_dt = self._resolve_now_expr(cur, now_ts)
            cur.execute(
                """
                SELECT l.worker_id, l.lease_id, l.fencing_token, l.expires_at, c.fencing_token
                FROM job_leases l
                JOIN job_fencing_counters c ON c.job_id = l.job_id
                WHERE l.job_id = %s
                """,
                (job_id,),
            )
            row = cur.fetchone()
            if row is None or now_dt.timestamp() >= _ts_to_epoch(row[3]):
                return False
            return (
                str(row[0]) == worker_id
                and str(row[1]) == lease_id
                and int(row[2]) == fencing_token
                and int(row[4]) == fencing_token
            )

        return bool(self._run_tx(_op))

    def is_owner(
        self,
        job_id: str,
        worker_id: str,
        *,
        lease_id: str | None = None,
        fencing_token: FencingToken | None = None,
        now_ts: float | None = None,
    ) -> bool:
        def _op(cur: Any) -> bool:
            now_dt = self._resolve_now_expr(cur, now_ts)
            cur.execute(
                "SELECT worker_id, lease_id, fencing_token, expires_at FROM job_leases WHERE job_id = %s",
                (job_id,),
            )
            row = cur.fetchone()
            if row is None or now_dt.timestamp() >= _ts_to_epoch(row[3]):
                return False
            if str(row[0]) != worker_id:
                return False
            if lease_id is not None and str(row[1]) != lease_id:
                return False
            if fencing_token is not None and int(row[2]) != fencing_token:
                return False
            return True

        return bool(self._run_tx(_op))

    def get_active_lease(self, job_id: str, *, now_ts: float | None = None) -> Lease | None:
        def _op(cur: Any) -> Lease | None:
            now_dt = self._resolve_now_expr(cur, now_ts)
            cur.execute(
                "SELECT job_id, worker_id, lease_id, fencing_token, acquired_at, heartbeat_at, expires_at "
                "FROM job_leases WHERE job_id = %s",
                (job_id,),
            )
            row = cur.fetchone()
            if row is None or now_dt.timestamp() >= _ts_to_epoch(row[6]):
                return None
            return self._row_to_lease(row)

        return self._run_tx(_op)

    def current_fencing_token(self, job_id: str) -> FencingToken:
        def _op(cur: Any) -> int:
            cur.execute(
                "SELECT fencing_token FROM job_fencing_counters WHERE job_id = %s",
                (job_id,),
            )
            row = cur.fetchone()
            return int(row[0]) if row is not None else 0

        return int(self._run_tx(_op))


def create_lease_coordinator(
    *,
    db_path_provider: Path | str | Callable[[], Path],
    backend_override: str | None = None,
    env: dict[str, str] | None = None,
    pg_connection_factory: Callable[[], Any] | None = None,
    default_ttl_sec: float = PostgresLeaseCoordinator.DEFAULT_TTL_SEC,
) -> tuple[LeaseCoordinator, str]:
    """Factory explícita de `LeaseCoordinator` (Fase 3.5F).

    - Por defecto (`SONORA_STATE_BACKEND` ausente o `"local"`): `SqliteLeaseCoordinator`.
    - Solo si `SONORA_STATE_BACKEND="postgres"` (o `backend_override="postgres"`):
      `PostgresLeaseCoordinator` usando `PostgresConfig.from_env()` SIN fallback silencioso a SQLite.
    """
    src = env if env is not None else os.environ
    mode = (backend_override if backend_override is not None else (src.get("SONORA_STATE_BACKEND") or "local")).strip().lower()
    if mode in ("", "local"):
        return SqliteLeaseCoordinator(db_path_provider, default_ttl_sec=default_ttl_sec), "local"
    if mode == "postgres":
        cfg = PostgresConfig.from_env(src)
        return (
            PostgresLeaseCoordinator(
                cfg,
                default_ttl_sec=default_ttl_sec,
                connection_factory=pg_connection_factory,
            ),
            "postgres",
        )
    raise StateRepositoryConfigurationError(
        f"SONORA_STATE_BACKEND inválido para LeaseCoordinator: '{mode}'. Valores soportados: 'local', 'postgres'."
    )
