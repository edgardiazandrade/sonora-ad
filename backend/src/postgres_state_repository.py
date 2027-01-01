"""Implementación PostgreSQL de `StateRepository` y migraciones versionadas (Fase 3.5E).

Persiste de forma durable en PostgreSQL:
1. Trabajos (`jobs`) y transiciones de estado protegidas con `SELECT ... FOR UPDATE`.
2. Referencias autoritativas de checkpoints (`checkpoint_references`), manteniendo los objetos
   físicos en `ObjectStorageAdapter` (R2 o almacenamiento local simulado).
3. Credenciales de instalación D03 (`client_credentials`), con HMAC-SHA256 + pepper obligatorio
   fuera de la base de datos y soporte de migración segura desde `sha256-legacy`.
4. Propiedad de paquetes privados (`package_owners`).
5. Cuotas y reservas idempotentes (`quota_records`, `quota_reservations`).

LIMITACIÓN INTENCIONAL (FASE 3.5E):
Esta fase NO implementa `PostgresLeaseCoordinator` ni leases distribuidos en PostgreSQL.
La coordinación de leases y `fencing_token` sigue delegada al `LeaseCoordinator` inyectado
(`SqliteLeaseCoordinator`) hasta la Fase 3.5F.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
import queue
import re
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlparse

from pydantic import BaseModel

from src.durable_storage import (
    DurableJobRecord,
    DurableJobState,
    DurableJobStore,
    INTERRUPTED_ACTIVE_STATES,
    OptimisticLockError,
)
from src.lease_coordinator import (
    FencingToken,
    FencingTokenMismatchError,
    LeaseAcquisitionResult,
    LeaseCoordinator,
    LeaseExpiredError,
    LocalLeaseCoordinator,
)
from src.state_repository import (
    CheckpointReference,
    ClientCredentialRecord,
    InvalidStateTransitionError,
    LocalStateRepository,
    PackageOwnerRecord,
    QuotaRecord,
    QuotaReservation,
    StateRepository,
    StateRepositoryConfigurationError,
    StateRepositoryError,
    StateRepositoryUnavailableError,
    hash_client_secret,
    validate_job_state_transition,
    verify_client_secret_hash,
)

DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations" / "postgres"
MIGRATION_ADVISORY_LOCK_KEY = 730918452019374611
_DSN_CRED_RE = re.compile(r"(postgres(?:ql)?://[^:/@\s]+:)([^@\s]+)(@)", re.IGNORECASE)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_RETRYABLE_PG_SQLSTATES = frozenset({"40001", "40P01"})  # serialization_failure, deadlock_detected


def _dedup_advisory_lock_key(owner_id: str, proxy_sha256: str, mode: str) -> int:
    digest = hashlib.sha256(f"sonorad:dedup:{owner_id}:{proxy_sha256}:{mode}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


def _sanitize_pg_message(msg: str, secrets_to_mask: tuple[str, ...] = ()) -> str:
    out = _DSN_CRED_RE.sub(r"\1[REDACTED]\3", str(msg or ""))
    for sec in secrets_to_mask:
        if sec and len(sec) >= 4:
            out = out.replace(sec, "[REDACTED]")
    return out[:300]


def _ts_to_epoch(val: Any) -> float:
    if val is None:
        return time.time()
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, dt.datetime):
        return val.timestamp()
    return time.time()


def _epoch_to_dt(val: float | None) -> dt.datetime | None:
    if val is None:
        return None
    return dt.datetime.fromtimestamp(float(val), tz=dt.timezone.utc)


class PostgresConfig(BaseModel):
    """Configuración explícita de conexión PostgreSQL (nunca expone DSN ni pepper en logs/repr)."""

    dsn: str
    credential_pepper: str
    pool_min: int = 1
    pool_max: int = 5
    pool_acquire_timeout_sec: float = 10.0
    pool_max_idle_sec: float = 60.0
    connect_timeout_sec: int = 10
    statement_timeout_ms: int = 15_000
    max_tx_retries: int = 3
    migrations_dir: str = str(DEFAULT_MIGRATIONS_DIR)

    def validated(self) -> "PostgresConfig":
        dsn = (self.dsn or "").strip()
        pepper = (self.credential_pepper or "").strip()
        if not dsn:
            raise StateRepositoryConfigurationError(
                "Falta SONORA_POSTGRES_DSN para inicializar PostgresStateRepository."
            )
        parsed = urlparse(dsn)
        if parsed.scheme not in ("postgresql", "postgres") or not parsed.hostname:
            raise StateRepositoryConfigurationError(
                "SONORA_POSTGRES_DSN debe usar esquema postgresql:// o postgres:// con host válido."
            )
        if not pepper or len(pepper) < 8:
            raise StateRepositoryConfigurationError(
                "Falta SONORA_CREDENTIAL_PEPPER (mínimo 8 caracteres). "
                "El modo PostgreSQL no permite iniciar sin pepper explícito."
            )
        pmin = max(1, int(self.pool_min))
        pmax = max(pmin, int(self.pool_max))
        return self.model_copy(
            update={
                "dsn": dsn,
                "credential_pepper": pepper,
                "pool_min": pmin,
                "pool_max": pmax,
                "pool_acquire_timeout_sec": max(0.05, float(self.pool_acquire_timeout_sec)),
                "pool_max_idle_sec": max(1.0, float(self.pool_max_idle_sec)),
                "connect_timeout_sec": max(1, int(self.connect_timeout_sec)),
                "statement_timeout_ms": max(500, int(self.statement_timeout_ms)),
                "max_tx_retries": max(0, min(8, int(self.max_tx_retries))),
            }
        )

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "PostgresConfig":
        src = env if env is not None else os.environ
        dsn = (src.get("SONORA_POSTGRES_DSN") or "").strip()
        pepper = (src.get("SONORA_CREDENTIAL_PEPPER") or src.get("SONORA_AUTH_PEPPER") or "").strip()

        def _int_env(name: str, default: int) -> int:
            raw = (src.get(name) or "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError as exc:
                raise StateRepositoryConfigurationError(f"Variable {name} inválida (se esperaba entero).") from exc

        return cls(
            dsn=dsn,
            credential_pepper=pepper,
            pool_min=_int_env("SONORA_POSTGRES_POOL_MIN", 1),
            pool_max=_int_env("SONORA_POSTGRES_POOL_MAX", 5),
            connect_timeout_sec=_int_env("SONORA_POSTGRES_CONNECT_TIMEOUT", 10),
            statement_timeout_ms=_int_env("SONORA_POSTGRES_STATEMENT_TIMEOUT", 15_000),
        ).validated()

    def safe_summary(self) -> dict[str, Any]:
        parsed = urlparse(self.dsn)
        return {
            "host": parsed.hostname or "",
            "port": parsed.port or 5432,
            "database": (parsed.path or "").lstrip("/"),
            "pool_min": self.pool_min,
            "pool_max": self.pool_max,
            "connect_timeout_sec": self.connect_timeout_sec,
            "statement_timeout_ms": self.statement_timeout_ms,
            "pepper_configured": bool(self.credential_pepper),
        }

    def __repr__(self) -> str:
        s = self.safe_summary()
        return (
            f"PostgresConfig(host={s['host']!r}, port={s['port']}, database={s['database']!r}, "
            f"pool={self.pool_min}..{self.pool_max}, credentials='[REDACTED]')"
        )

    def __str__(self) -> str:
        return self.__repr__()


class PostgresConnectionManager:
    """Gestor acotado y fork-safe de conexiones PostgreSQL por proceso (Fase 3.5I.5).

    Características:
    - Limita estrictamente las conexiones simultáneas por proceso a `max_size` (`pool_max`)
      mediante `threading.BoundedSemaphore` con timeout explícito (`acquire_timeout_sec`).
    - Reutiliza conexiones saludables dentro del mismo proceso (`queue.LifoQueue`) y descarta
      inmediatamente conexiones cerradas, dañadas o con inactividad superior a `max_idle_sec`.
    - Detecta cambios de PID tras `fork` para jamás compartir sockets entre procesos.
    - No requiere `psycopg_pool`; funciona con `psycopg` v3, `psycopg2` y `connection_factory`.
    - Expone `close()` para cierre limpio en el shutdown del `lifespan` de FastAPI.
    """

    def __init__(
        self,
        open_fn: Callable[[], Any],
        *,
        max_size: int = 5,
        acquire_timeout_sec: float = 10.0,
        max_idle_sec: float = 60.0,
        reuse_idle: bool = True,
    ) -> None:
        self._open_fn = open_fn
        self.max_size = max(1, int(max_size))
        self.acquire_timeout_sec = max(0.05, float(acquire_timeout_sec))
        self.max_idle_sec = max(1.0, float(max_idle_sec))
        self.reuse_idle = bool(reuse_idle)
        self._lock = threading.Lock()
        self._init_process_state()
        self._closed = False
        self._created = 0
        self._reused = 0
        self._discarded = 0
        self._timeouts = 0
        self._active = 0

    def _init_process_state(self) -> None:
        self._pid = os.getpid()
        self._sem = threading.BoundedSemaphore(self.max_size)
        self._idle: queue.LifoQueue[tuple[Any, float]] = queue.LifoQueue(maxsize=self.max_size)

    def _ensure_same_pid(self) -> None:
        cur_pid = os.getpid()
        if cur_pid != self._pid:
            with self._lock:
                if cur_pid != self._pid:
                    self._init_process_state()
                    self._active = 0
                    self._closed = False

    @staticmethod
    def _is_conn_closed(conn: Any) -> bool:
        try:
            return bool(getattr(conn, "closed", False))
        except Exception:
            return True

    @staticmethod
    def _safe_close(conn: Any) -> None:
        try:
            conn.close()
        except Exception:
            pass

    @contextmanager
    def connection(self) -> Iterator[Any]:
        self._ensure_same_pid()
        if self._closed:
            raise StateRepositoryUnavailableError("El gestor de conexiones PostgreSQL ya fue cerrado.")
        acquired = self._sem.acquire(timeout=self.acquire_timeout_sec)
        if not acquired:
            with self._lock:
                self._timeouts += 1
            raise StateRepositoryUnavailableError(
                f"Timeout ({self.acquire_timeout_sec:.2f}s) esperando conexión PostgreSQL disponible (pool_max={self.max_size})."
            )

        conn: Any = None
        broken = False
        try:
            with self._lock:
                self._active += 1
            now = time.monotonic()
            while True:
                try:
                    candidate, idle_since = self._idle.get_nowait()
                except queue.Empty:
                    break
                if self._is_conn_closed(candidate) or (now - idle_since) > self.max_idle_sec:
                    self._safe_close(candidate)
                    with self._lock:
                        self._discarded += 1
                    continue
                conn = candidate
                with self._lock:
                    self._reused += 1
                break

            if conn is None:
                conn = self._open_fn()
                with self._lock:
                    self._created += 1

            try:
                yield conn
            except Exception as exc:
                # Errores de dominio / negocio no dañan la conexión; errores de transporte/driver sí
                if not isinstance(
                    exc,
                    (
                        InvalidStateTransitionError,
                        FencingTokenMismatchError,
                        LeaseExpiredError,
                        OptimisticLockError,
                        KeyError,
                        PermissionError,
                        ValueError,
                        StateRepositoryConfigurationError,
                        StateRepositoryError,
                    ),
                ):
                    broken = True
                raise
        finally:
            if conn is not None:
                if broken or not self.reuse_idle or self._closed or self._is_conn_closed(conn):
                    self._safe_close(conn)
                    with self._lock:
                        self._discarded += 1
                else:
                    try:
                        self._idle.put_nowait((conn, time.monotonic()))
                    except queue.Full:
                        self._safe_close(conn)
                        with self._lock:
                            self._discarded += 1
            with self._lock:
                self._active = max(0, self._active - 1)
            self._sem.release()

    def close(self) -> None:
        self._closed = True
        while True:
            try:
                conn, _ = self._idle.get_nowait()
            except queue.Empty:
                break
            self._safe_close(conn)

    def reopen(self) -> None:
        self._ensure_same_pid()
        self._closed = False

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "pid": self._pid,
                "max_size": self.max_size,
                "active": self._active,
                "idle": self._idle.qsize(),
                "created": self._created,
                "reused": self._reused,
                "discarded": self._discarded,
                "timeouts": self._timeouts,
                "closed": self._closed,
            }


class PostgresStateRepository(StateRepository):
    """Repositorio de estado durable sobre PostgreSQL (DB-API 2.0 / psycopg / psycopg2)."""

    def __init__(
        self,
        config: PostgresConfig,
        *,
        lease_coordinator: LeaseCoordinator | None = None,
        connection_factory: Callable[[], Any] | None = None,
        connection_manager: PostgresConnectionManager | None = None,
        auto_migrate: bool = False,
    ) -> None:
        self.config = config.validated()
        self.leases: LeaseCoordinator = lease_coordinator or LocalLeaseCoordinator()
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
            "legacy_hash_migrations": 0,
        }
        if auto_migrate:
            self.apply_migrations()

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
                    f"No se pudo abrir conexión PostgreSQL: {_sanitize_pg_message(str(exc), self._secrets_mask)}"
                ) from exc

        # Importación diferida de psycopg (v3) o psycopg2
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
                "Se requiere 'psycopg' o 'psycopg2' instalado para conectar con PostgreSQL real."
            ) from exc
        except Exception as exc:
            raise StateRepositoryUnavailableError(
                f"No se pudo conectar con PostgreSQL: {_sanitize_pg_message(str(exc), self._secrets_mask)}"
            ) from exc

    @staticmethod
    def _extract_sqlstate(exc: Exception) -> str:
        return str(getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None) or "")

    def _run_tx(self, fn: Callable[[Any], Any], *, apply_timeout: bool = True) -> Any:
        attempt = 0
        while True:
            try:
                with self._conn_manager.connection() as conn:
                    try:
                        cur = conn.cursor()
                        try:
                            if apply_timeout:
                                try:
                                    cur.execute(f"SET LOCAL statement_timeout = {int(self.config.statement_timeout_ms)}")
                                except Exception:
                                    # Algunos simuladores SQL en pruebas unitarias no implementan SET LOCAL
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
            except (
                InvalidStateTransitionError,
                FencingTokenMismatchError,
                LeaseExpiredError,
                OptimisticLockError,
                KeyError,
                PermissionError,
                ValueError,
                StateRepositoryConfigurationError,
                StateRepositoryUnavailableError,
                StateRepositoryError,
            ):
                raise
            except Exception as exc:
                sqlstate = self._extract_sqlstate(exc)
                if sqlstate in _RETRYABLE_PG_SQLSTATES and attempt < self.config.max_tx_retries:
                    attempt += 1
                    self.metrics["tx_retries"] += 1
                    time.sleep(0.02 * attempt)
                    continue
                raise StateRepositoryUnavailableError(
                    f"Error transaccional en PostgreSQL (sqlstate={sqlstate or 'N/A'}): "
                    f"{_sanitize_pg_message(str(exc), self._secrets_mask)}"
                ) from exc

    def apply_migrations(
        self,
        migrations_dir: Path | None = None,
        *,
        _on_lock_acquired: Callable[[], None] | None = None,
    ) -> list[int]:
        """Aplica migraciones SQL versionadas de forma idempotente y segura ante concurrencia.

        Adquiere `pg_advisory_xact_lock(MIGRATION_ADVISORY_LOCK_KEY)` al inicio de la transacción
        para serializar arranques simultáneos de múltiples instancias; el bloqueo se libera
        automáticamente al confirmar o revertir la transacción.
        """
        mdir = Path(migrations_dir or self.config.migrations_dir)
        if not mdir.is_dir():
            raise StateRepositoryConfigurationError(f"Directorio de migraciones no encontrado: {mdir}")
        files = sorted(mdir.glob("*.sql"))
        applied_now: list[int] = []

        def _op(cur: Any) -> list[int]:
            # 1. Bloqueo asesor transaccional antes de consultar schema_migrations
            try:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_ADVISORY_LOCK_KEY,))
            except Exception as lock_exc:
                # Solo omitir si un simulador SQLite en pruebas unitarias no implementa pg_advisory_xact_lock
                if self._conn_factory is None:
                    raise
                if "pg_advisory_xact_lock" not in str(lock_exc).lower():
                    raise
            if _on_lock_acquired is not None:
                _on_lock_acquired()

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            cur.execute("SELECT version FROM schema_migrations")
            existing = {int(row[0]) for row in (cur.fetchall() or [])}
            for sql_file in files:
                m = re.match(r"^(\d+)_(.+)\.sql$", sql_file.name)
                if not m:
                    continue
                ver = int(m.group(1))
                if ver in existing:
                    continue
                sql_text = sql_file.read_text(encoding="utf-8")
                for stmt in [s.strip() for s in sql_text.split(";") if s.strip()]:
                    cur.execute(stmt)
                cur.execute(
                    "INSERT INTO schema_migrations (version, name) VALUES (%s, %s)",
                    (ver, sql_file.name),
                )
                applied_now.append(ver)
            return applied_now

        return self._run_tx(_op, apply_timeout=False)

    def _uses_pg_leases(self) -> bool:
        return type(self.leases).__name__ == "PostgresLeaseCoordinator"

    def _assert_fencing_in_tx(
        self,
        cur: Any,
        job_id: str,
        fencing_token: FencingToken | None,
        *,
        worker_id: str | None = None,
        lease_id: str | None = None,
        now_ts: float | None = None,
    ) -> None:
        """Valida fencing_token y vigencia del lease ATÓMICAMENTE dentro de la misma transacción PostgreSQL (cero TOCTOU)."""
        if fencing_token is None:
            return
        if not self._uses_pg_leases():
            self._assert_fencing_token(
                job_id,
                fencing_token,
                worker_id=worker_id,
                lease_id=lease_id,
                now_ts=now_ts,
            )
            return

        # Orden fijo de bloqueos: 1) job_fencing_counters -> 2) job_leases -> 3) tabla destino
        cur.execute(
            "SELECT fencing_token FROM job_fencing_counters WHERE job_id = %s FOR UPDATE",
            (job_id,),
        )
        ctr_row = cur.fetchone()
        cur_ft = int(ctr_row[0]) if ctr_row is not None else 0
        if cur_ft <= 0 or cur_ft != fencing_token:
            raise FencingTokenMismatchError(
                f"Fencing token obsoleto o inválido para trabajo '{job_id}': recibido={fencing_token}, vigente={cur_ft}."
            )

        if now_ts is not None:
            now_epoch = float(now_ts)
        else:
            cur.execute("SELECT NOW()")
            now_epoch = _ts_to_epoch(cur.fetchone()[0])

        cur.execute(
            "SELECT worker_id, lease_id, fencing_token, expires_at FROM job_leases WHERE job_id = %s FOR UPDATE",
            (job_id,),
        )
        lrow = cur.fetchone()
        if lrow is None or now_epoch >= _ts_to_epoch(lrow[3]):
            raise LeaseExpiredError(
                f"Lease de trabajo '{job_id}' expirado o ausente en confirmación autoritativa (token={fencing_token})."
            )
        if int(lrow[2]) != fencing_token:
            raise FencingTokenMismatchError(
                f"Fencing token del lease ({lrow[2]}) no coincide con recibido ({fencing_token}) en '{job_id}'."
            )
        if worker_id is not None and str(lrow[0]) != worker_id:
            raise FencingTokenMismatchError(
                f"Propietario del lease ('{lrow[0]}') no coincide con worker '{worker_id}' en '{job_id}'."
            )
        if lease_id is not None and str(lrow[1]) != lease_id:
            raise FencingTokenMismatchError(
                f"lease_id obsoleto ('{lease_id}' != '{lrow[1]}') en '{job_id}'."
            )

    def _assert_fencing_token(
        self,
        job_id: str,
        fencing_token: FencingToken | None,
        *,
        worker_id: str | None = None,
        lease_id: str | None = None,
        now_ts: float | None = None,
    ) -> None:
        if fencing_token is None:
            return
        if not self.validate_fencing_token(job_id, fencing_token):
            raise FencingTokenMismatchError(
                f"Fencing token obsoleto o inválido para trabajo '{job_id}': recibido={fencing_token}, "
                f"vigente={self.leases.current_fencing_token(job_id)}."
            )
        if worker_id is not None and lease_id is not None:
            if not self.leases.validate(job_id, worker_id, lease_id, fencing_token, now_ts=now_ts):
                current_ft = self.leases.current_fencing_token(job_id)
                if current_ft != fencing_token:
                    raise FencingTokenMismatchError(
                        f"Fencing token obsoleto para trabajo '{job_id}': recibido={fencing_token}, vigente={current_ft}."
                    )
                raise LeaseExpiredError(
                    f"Lease '{lease_id}' de worker '{worker_id}' para '{job_id}' expirado o liberado."
                )

    @staticmethod
    def _decode_json(val: Any, default: Any) -> Any:
        if val is None:
            return default
        if isinstance(val, (dict, list)):
            return val
        try:
            return json.loads(str(val))
        except Exception:
            return default

    def _row_to_job(self, row: tuple[Any, ...]) -> DurableJobRecord:
        return DurableJobRecord(
            job_id=str(row[0]),
            work_id=str(row[1]),
            owner_id=str(row[2]),
            source_kind=str(row[3]),
            mode=str(row[4]),
            original_filename=str(row[5] or ""),
            proxy_sha256=str(row[6] or ""),
            processing_params=self._decode_json(row[7], {}),
            planned_blocks=self._decode_json(row[8], []),
            identification=self._decode_json(row[9], None),
            state=DurableJobState(str(row[10])),
            created_at=_ts_to_epoch(row[11]),
            updated_at=_ts_to_epoch(row[12]),
            progress_percent=int(row[13] or 0),
            progress_message=str(row[14] or ""),
            total_blocks=int(row[15] or 0),
            completed_blocks=int(row[16] or 0),
            error_report=self._decode_json(row[17], None),
            proxy_key=str(row[18]) if row[18] is not None else None,
            manifest_key=str(row[19]) if row[19] is not None else None,
            identification_key=str(row[20]) if row[20] is not None else None,
            expires_at=_ts_to_epoch(row[21]) if row[21] is not None else None,
            version=int(row[22] or 1),
            schema_version=int(row[23] or 1),
        )

    _JOB_SELECT_COLS = (
        "job_id, work_id, owner_id, source_kind, mode, original_filename, proxy_sha256, "
        "processing_params, planned_blocks, identification, state, created_at, updated_at, "
        "progress_percent, progress_message, total_blocks, completed_blocks, error_report, "
        "proxy_key, manifest_key, identification_key, expires_at, version, schema_version"
    )

    # --- Trabajos ---
    def create_job(
        self,
        *,
        job_id: str,
        work_id: str,
        owner_id: str,
        source_kind: str = "local",
        mode: str = "both",
        original_filename: str = "",
        proxy_sha256: str = "",
        processing_params: dict[str, Any] | None = None,
        total_blocks: int = 0,
        ttl_sec: float | None = 86_400.0,
    ) -> tuple[DurableJobRecord, bool]:
        params = dict(processing_params or {})
        target_cfg = DurableJobStore._extract_dedup_config(mode, params)
        expires_dt = _epoch_to_dt(time.time() + ttl_sec) if (ttl_sec and ttl_sec > 0) else None

        def _op(cur: Any) -> tuple[DurableJobRecord, bool]:
            if proxy_sha256:
                lock_key = _dedup_advisory_lock_key(owner_id, proxy_sha256, mode)
                try:
                    cur.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
                except Exception as lock_exc:
                    if self._conn_factory is None:
                        raise
                    if "pg_advisory_xact_lock" not in str(lock_exc).lower():
                        raise

            cur.execute(f"SELECT {self._JOB_SELECT_COLS} FROM jobs WHERE job_id = %s FOR UPDATE", (job_id,))
            row = cur.fetchone()
            if row is not None:
                return self._row_to_job(row), False

            if proxy_sha256:
                cur.execute(
                    f"SELECT {self._JOB_SELECT_COLS} FROM jobs "
                    "WHERE owner_id = %s AND proxy_sha256 = %s AND mode = %s "
                    "AND state NOT IN ('FAILED', 'CANCELLED') FOR UPDATE",
                    (owner_id, proxy_sha256, mode),
                )
                for dup_row in cur.fetchall() or []:
                    cand = self._row_to_job(dup_row)
                    if DurableJobStore._extract_dedup_config(cand.mode, cand.processing_params) == target_cfg:
                        return cand, False

            cur.execute(
                """
                INSERT INTO jobs (
                    job_id, work_id, owner_id, source_kind, mode, original_filename, proxy_sha256,
                    processing_params, planned_blocks, state, total_blocks, expires_at, version, schema_version
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1, 1)
                """,
                (
                    job_id,
                    work_id,
                    owner_id,
                    source_kind,
                    mode,
                    original_filename,
                    proxy_sha256,
                    json.dumps(params, ensure_ascii=False),
                    "[]",
                    DurableJobState.CREATED.value,
                    max(0, int(total_blocks)),
                    expires_dt,
                ),
            )
            cur.execute(f"SELECT {self._JOB_SELECT_COLS} FROM jobs WHERE job_id = %s", (job_id,))
            return self._row_to_job(cur.fetchone()), True

        return self._run_tx(_op)

    def get_job(self, job_id: str) -> DurableJobRecord | None:
        def _op(cur: Any) -> DurableJobRecord | None:
            cur.execute(f"SELECT {self._JOB_SELECT_COLS} FROM jobs WHERE job_id = %s", (job_id,))
            row = cur.fetchone()
            return self._row_to_job(row) if row is not None else None

        return self._run_tx(_op)

    def update_job_state(
        self,
        job_id: str,
        new_state: DurableJobState,
        *,
        expected_version: int | None = None,
        fencing_token: FencingToken | None = None,
        worker_id: str | None = None,
        lease_id: str | None = None,
        now_ts: float | None = None,
        progress_percent: int | None = None,
        progress_message: str | None = None,
        total_blocks: int | None = None,
        completed_blocks: int | None = None,
        proxy_sha256: str | None = None,
        proxy_key: str | None = None,
        manifest_key: str | None = None,
        identification_key: str | None = None,
        identification: dict[str, Any] | None = None,
        planned_blocks: list[dict[str, Any]] | None = None,
        error_report: dict[str, Any] | None = None,
        clear_error: bool = False,
        events_sink: list[dict[str, Any]] | None = None,
    ) -> DurableJobRecord:
        def _op(cur: Any) -> DurableJobRecord:
            self._assert_fencing_in_tx(
                cur,
                job_id,
                fencing_token,
                worker_id=worker_id,
                lease_id=lease_id,
                now_ts=now_ts,
            )
            cur.execute(f"SELECT {self._JOB_SELECT_COLS} FROM jobs WHERE job_id = %s FOR UPDATE", (job_id,))
            row = cur.fetchone()
            if row is None:
                raise KeyError(f"Trabajo '{job_id}' no encontrado.")
            current = self._row_to_job(row)
            if expected_version is not None and current.version != expected_version:
                raise OptimisticLockError(
                    f"Conflicto de versión para {job_id}: esperada={expected_version}, actual={current.version}."
                )
            validate_job_state_transition(current.state, new_state)

            new_pct = max(0, min(100, int(progress_percent))) if progress_percent is not None else current.progress_percent
            new_msg = progress_message if progress_message is not None else current.progress_message
            new_tot = max(0, int(total_blocks)) if total_blocks is not None else current.total_blocks
            new_comp = max(0, int(completed_blocks)) if completed_blocks is not None else current.completed_blocks
            new_psha = proxy_sha256 if proxy_sha256 is not None else current.proxy_sha256
            new_pkey = proxy_key if proxy_key is not None else current.proxy_key
            new_mkey = manifest_key if manifest_key is not None else current.manifest_key
            new_ikey = identification_key if identification_key is not None else current.identification_key
            new_ident = identification if identification is not None else current.identification
            new_planned = planned_blocks if planned_blocks is not None else current.planned_blocks
            new_err = None if clear_error else (error_report if error_report is not None else current.error_report)

            cur.execute(
                """
                UPDATE jobs SET
                    state = %s,
                    updated_at = NOW(),
                    completed_at = CASE WHEN %s = 'COMPLETED' THEN NOW() ELSE completed_at END,
                    progress_percent = %s,
                    progress_message = %s,
                    total_blocks = %s,
                    completed_blocks = %s,
                    proxy_sha256 = %s,
                    proxy_key = %s,
                    manifest_key = %s,
                    identification_key = %s,
                    identification = %s,
                    planned_blocks = %s,
                    error_report = %s,
                    version = version + 1
                WHERE job_id = %s
                """,
                (
                    new_state.value,
                    new_state.value,
                    new_pct,
                    new_msg,
                    new_tot,
                    new_comp,
                    new_psha,
                    new_pkey,
                    new_mkey,
                    new_ikey,
                    json.dumps(new_ident, ensure_ascii=False) if new_ident is not None else None,
                    json.dumps(new_planned, ensure_ascii=False),
                    json.dumps(new_err, ensure_ascii=False) if new_err is not None else None,
                    job_id,
                ),
            )
            cur.execute(f"SELECT {self._JOB_SELECT_COLS} FROM jobs WHERE job_id = %s", (job_id,))
            return self._row_to_job(cur.fetchone())

        return self._run_tx(_op)

    def list_recoverable_jobs(self) -> list[DurableJobRecord]:
        target_states = tuple(sorted({s.value for s in INTERRUPTED_ACTIVE_STATES} | {DurableJobState.RECOVERABLE.value}))

        def _op(cur: Any) -> list[DurableJobRecord]:
            placeholders = ", ".join(["%s"] * len(target_states))
            cur.execute(f"SELECT {self._JOB_SELECT_COLS} FROM jobs WHERE state IN ({placeholders})", target_states)
            return [self._row_to_job(r) for r in (cur.fetchall() or [])]

        return self._run_tx(_op)

    def update_job_progress(
        self,
        job_id: str,
        *,
        progress_percent: int,
        progress_message: str,
        completed_blocks: int | None = None,
        fencing_token: FencingToken | None = None,
    ) -> DurableJobRecord:
        current = self.get_job(job_id)
        if current is None:
            raise KeyError(f"Trabajo '{job_id}' no encontrado.")
        return self.update_job_state(
            job_id,
            current.state,
            fencing_token=fencing_token,
            progress_percent=progress_percent,
            progress_message=progress_message,
            completed_blocks=completed_blocks,
        )

    def cancel_job(self, job_id: str, *, owner_id: str) -> DurableJobRecord:
        def _op(cur: Any) -> DurableJobRecord:
            cur.execute(f"SELECT {self._JOB_SELECT_COLS} FROM jobs WHERE job_id = %s FOR UPDATE", (job_id,))
            row = cur.fetchone()
            if row is None:
                raise KeyError(f"Trabajo '{job_id}' no encontrado.")
            current = self._row_to_job(row)
            if current.owner_id != owner_id:
                raise PermissionError(f"El usuario '{owner_id}' no es propietario del trabajo '{job_id}'.")
            validate_job_state_transition(current.state, DurableJobState.CANCELLED)
            cur.execute(
                """
                UPDATE jobs SET state = 'CANCELLED', updated_at = NOW(),
                    progress_message = 'Trabajo cancelado por el usuario.', version = version + 1
                WHERE job_id = %s
                """,
                (job_id,),
            )
            cur.execute(f"SELECT {self._JOB_SELECT_COLS} FROM jobs WHERE job_id = %s", (job_id,))
            return self._row_to_job(cur.fetchone())

        return self._run_tx(_op)

    def find_duplicate_job(
        self,
        *,
        owner_id: str,
        proxy_sha256: str,
        mode: str,
        processing_params: dict[str, Any] | None = None,
    ) -> DurableJobRecord | None:
        if not proxy_sha256:
            return None
        target_cfg = DurableJobStore._extract_dedup_config(mode, processing_params)

        def _op(cur: Any) -> DurableJobRecord | None:
            cur.execute(
                f"SELECT {self._JOB_SELECT_COLS} FROM jobs "
                "WHERE owner_id = %s AND proxy_sha256 = %s AND mode = %s "
                "AND state NOT IN ('FAILED', 'CANCELLED')",
                (owner_id, proxy_sha256, mode),
            )
            for row in cur.fetchall() or []:
                rec = self._row_to_job(row)
                if DurableJobStore._extract_dedup_config(rec.mode, rec.processing_params) == target_cfg:
                    return rec
            return None

        return self._run_tx(_op)

    # --- Credenciales D03 ---
    def register_client(
        self,
        *,
        client_id: str,
        client_secret: str,
        ip_hash: str = "",
        expires_at: float | None = None,
    ) -> ClientCredentialRecord:
        if not client_id or not client_secret:
            raise ValueError("client_id y client_secret son obligatorios.")
        secret_hash, scheme = hash_client_secret(client_secret, pepper=self.config.credential_pepper)
        exp_dt = _epoch_to_dt(expires_at)

        def _op(cur: Any) -> ClientCredentialRecord:
            cur.execute(
                """
                INSERT INTO client_credentials
                (client_id, secret_hash, hash_scheme, secret_version, ip_hash, revoked, revoked_at, expires_at, created_at, updated_at, last_seen_at)
                VALUES (%s, %s, %s, 1, %s, FALSE, NULL, %s, NOW(), NOW(), NOW())
                ON CONFLICT (client_id) DO UPDATE SET
                    secret_hash = EXCLUDED.secret_hash,
                    hash_scheme = EXCLUDED.hash_scheme,
                    secret_version = client_credentials.secret_version + 1,
                    ip_hash = EXCLUDED.ip_hash,
                    revoked = FALSE,
                    revoked_at = NULL,
                    expires_at = EXCLUDED.expires_at,
                    updated_at = NOW(),
                    last_seen_at = NOW()
                """,
                (client_id, secret_hash, scheme, ip_hash, exp_dt),
            )
            cur.execute(
                "SELECT client_id, secret_hash, hash_scheme, secret_version, ip_hash, revoked, revoked_at, expires_at, created_at, last_seen_at "
                "FROM client_credentials WHERE client_id = %s",
                (client_id,),
            )
            r = cur.fetchone()
            return ClientCredentialRecord(
                client_id=str(r[0]),
                secret_hash=str(r[1]),
                hash_scheme=str(r[2]),
                secret_version=int(r[3]),
                ip_hash=str(r[4] or ""),
                revoked=bool(r[5]),
                revoked_at=_ts_to_epoch(r[6]) if r[6] is not None else None,
                expires_at=_ts_to_epoch(r[7]) if r[7] is not None else None,
                created_at=_ts_to_epoch(r[8]),
                last_seen_at=_ts_to_epoch(r[9]),
            )

        return self._run_tx(_op)

    def import_legacy_credential(
        self,
        *,
        client_id: str,
        legacy_sha256_hash: str,
        ip_hash: str = "",
        revoked: bool = False,
    ) -> ClientCredentialRecord:
        """Importa una credencial heredada `sha256-legacy` validando estrictamente su formato antes de migrar."""
        clean_hash = (legacy_sha256_hash or "").strip().lower()
        if not client_id or not _SHA256_HEX_RE.match(clean_hash):
            raise ValueError("Hash SHA-256 heredado inválido; no se migra una credencial con formato no verificable.")

        def _op(cur: Any) -> ClientCredentialRecord:
            cur.execute(
                """
                INSERT INTO client_credentials
                (client_id, secret_hash, hash_scheme, secret_version, ip_hash, revoked, revoked_at, created_at, updated_at, last_seen_at)
                VALUES (%s, %s, 'sha256-legacy', 1, %s, %s, CASE WHEN %s THEN NOW() ELSE NULL END, NOW(), NOW(), NOW())
                ON CONFLICT (client_id) DO NOTHING
                """,
                (client_id, clean_hash, ip_hash, bool(revoked), bool(revoked)),
            )
            cur.execute(
                "SELECT client_id, secret_hash, hash_scheme, secret_version, ip_hash, revoked, revoked_at, expires_at, created_at, last_seen_at "
                "FROM client_credentials WHERE client_id = %s",
                (client_id,),
            )
            r = cur.fetchone()
            return ClientCredentialRecord(
                client_id=str(r[0]),
                secret_hash=str(r[1]),
                hash_scheme=str(r[2]),
                secret_version=int(r[3]),
                ip_hash=str(r[4] or ""),
                revoked=bool(r[5]),
                revoked_at=_ts_to_epoch(r[6]) if r[6] is not None else None,
                expires_at=_ts_to_epoch(r[7]) if r[7] is not None else None,
                created_at=_ts_to_epoch(r[8]),
                last_seen_at=_ts_to_epoch(r[9]),
            )

        return self._run_tx(_op)

    def verify_client_credentials_status(
        self,
        client_id: str,
        client_secret: str,
        *,
        now_ts: float | None = None,
    ) -> str:
        """Verifica en modo lectura y distingue: 'ok', 'not_found', 'revoked', 'expired' o 'invalid_secret'."""
        def _op(cur: Any) -> str:
            cur.execute(
                "SELECT secret_hash, hash_scheme, revoked, expires_at, (expires_at IS NOT NULL AND expires_at <= NOW()) AS is_expired "
                "FROM client_credentials WHERE client_id = %s",
                (client_id,),
            )
            r = cur.fetchone()
            if r is None:
                return "not_found"
            stored_hash, scheme, revoked, exp_val, db_expired = str(r[0]), str(r[1]), bool(r[2]), r[3], bool(r[4])
            if revoked:
                return "revoked"
            if now_ts is not None and exp_val is not None:
                if float(now_ts) >= _ts_to_epoch(exp_val):
                    return "expired"
            elif db_expired:
                return "expired"
            if scheme not in ("hmac-sha256-v1", "sha256-legacy"):
                return "invalid_secret"
            ok = verify_client_secret_hash(
                client_secret,
                stored_hash,
                scheme,
                pepper=self.config.credential_pepper,
            )
            return "ok" if ok else "invalid_secret"

        return str(self._run_tx(_op))

    def verify_client_credentials(
        self,
        client_id: str,
        client_secret: str,
        *,
        now_ts: float | None = None,
        auto_upgrade_legacy: bool = True,
    ) -> bool:
        """Verifica credencial en tiempo constante; opcionalmente actualiza `sha256-legacy` verificado a `hmac-sha256-v1`."""
        def _op(cur: Any) -> bool:
            cur.execute(
                "SELECT secret_hash, hash_scheme, revoked, expires_at, (expires_at IS NOT NULL AND expires_at <= NOW()) AS is_expired "
                "FROM client_credentials WHERE client_id = %s FOR UPDATE",
                (client_id,),
            )
            r = cur.fetchone()
            if r is None:
                return False
            stored_hash, scheme, revoked, exp_val, db_expired = str(r[0]), str(r[1]), bool(r[2]), r[3], bool(r[4])
            if revoked:
                return False
            if now_ts is not None and exp_val is not None:
                if float(now_ts) >= _ts_to_epoch(exp_val):
                    return False
            elif db_expired:
                return False

            if scheme not in ("hmac-sha256-v1", "sha256-legacy"):
                return False
            ok = verify_client_secret_hash(
                client_secret,
                stored_hash,
                scheme,
                pepper=self.config.credential_pepper,
            )
            if not ok:
                return False

            if auto_upgrade_legacy and scheme == "sha256-legacy" and _SHA256_HEX_RE.match(stored_hash):
                new_hash, new_scheme = hash_client_secret(client_secret, pepper=self.config.credential_pepper)
                cur.execute(
                    """
                    UPDATE client_credentials
                    SET secret_hash = %s, hash_scheme = %s, secret_version = secret_version + 1,
                        updated_at = NOW(), last_seen_at = NOW()
                    WHERE client_id = %s
                    """,
                    (new_hash, new_scheme, client_id),
                )
                self.metrics["legacy_hash_migrations"] += 1
            else:
                cur.execute("UPDATE client_credentials SET last_seen_at = NOW() WHERE client_id = %s", (client_id,))
            return True

        return bool(self._run_tx(_op))

    def expire_stale_quota_reservations(
        self,
        *,
        max_age_sec: float = 1800.0,
        now_ts: float | None = None,
    ) -> int:
        cutoff_dt = _epoch_to_dt((float(now_ts) if now_ts is not None else time.time()) - max(0.0, float(max_age_sec)))

        def _op(cur: Any) -> int:
            cur.execute(
                "SELECT reservation_id, day, scope, estimated_tokens "
                "FROM quota_reservations WHERE status = 'RESERVED' AND created_at <= %s FOR UPDATE",
                (cutoff_dt,),
            )
            rows = cur.fetchall() or []
            if not rows:
                return 0
            for r in rows:
                rid, day, scope, est = str(r[0]), str(r[1]), str(r[2]), int(r[3])
                cur.execute(
                    "UPDATE quota_reservations SET status = 'EXPIRED', released_at = NOW() WHERE reservation_id = %s",
                    (rid,),
                )
                cur.execute(
                    "UPDATE quota_records SET reserved_tokens = GREATEST(0, reserved_tokens - %s), updated_at = NOW() "
                    "WHERE day = %s AND scope = %s",
                    (est, day, scope),
                )
            return len(rows)

        return int(self._run_tx(_op))

    def revoke_client(self, client_id: str) -> bool:
        def _op(cur: Any) -> bool:
            cur.execute(
                "UPDATE client_credentials SET revoked = TRUE, revoked_at = NOW(), updated_at = NOW() WHERE client_id = %s",
                (client_id,),
            )
            return int(getattr(cur, "rowcount", 0)) > 0

        return bool(self._run_tx(_op))

    def rotate_client_secret(self, client_id: str, new_secret: str) -> ClientCredentialRecord:
        if not new_secret:
            raise ValueError("El nuevo secreto no puede estar vacío.")
        new_hash, new_scheme = hash_client_secret(new_secret, pepper=self.config.credential_pepper)

        def _op(cur: Any) -> ClientCredentialRecord:
            cur.execute(
                "SELECT revoked FROM client_credentials WHERE client_id = %s FOR UPDATE",
                (client_id,),
            )
            r = cur.fetchone()
            if r is None:
                raise KeyError(f"Cliente '{client_id}' no registrado.")
            if bool(r[0]):
                raise PermissionError(f"Cliente '{client_id}' revocado; no se puede rotar secreto.")
            cur.execute(
                """
                UPDATE client_credentials
                SET secret_hash = %s, hash_scheme = %s, secret_version = secret_version + 1,
                    updated_at = NOW(), last_seen_at = NOW()
                WHERE client_id = %s
                """,
                (new_hash, new_scheme, client_id),
            )
            cur.execute(
                "SELECT client_id, secret_hash, hash_scheme, secret_version, ip_hash, revoked, revoked_at, expires_at, created_at, last_seen_at "
                "FROM client_credentials WHERE client_id = %s",
                (client_id,),
            )
            row = cur.fetchone()
            return ClientCredentialRecord(
                client_id=str(row[0]),
                secret_hash=str(row[1]),
                hash_scheme=str(row[2]),
                secret_version=int(row[3]),
                ip_hash=str(row[4] or ""),
                revoked=bool(row[5]),
                revoked_at=_ts_to_epoch(row[6]) if row[6] is not None else None,
                expires_at=_ts_to_epoch(row[7]) if row[7] is not None else None,
                created_at=_ts_to_epoch(row[8]),
                last_seen_at=_ts_to_epoch(row[9]),
            )

        return self._run_tx(_op)

    def update_client_last_seen(self, client_id: str, *, now_ts: float | None = None) -> None:
        def _op(cur: Any) -> None:
            cur.execute("UPDATE client_credentials SET last_seen_at = NOW() WHERE client_id = %s", (client_id,))

        self._run_tx(_op)

    # --- Ownership ---
    def save_package_owner(
        self,
        work_id: str,
        owner_id: str,
        *,
        source_type: str = "local",
        job_id: str = "",
    ) -> PackageOwnerRecord:
        def _op(cur: Any) -> PackageOwnerRecord:
            cur.execute(
                """
                INSERT INTO package_owners (work_id, owner_id, source_type, job_id, created_at, updated_at)
                VALUES (%s, %s, %s, %s, NOW(), NOW())
                ON CONFLICT (work_id) DO UPDATE SET
                    owner_id = EXCLUDED.owner_id,
                    source_type = EXCLUDED.source_type,
                    job_id = EXCLUDED.job_id,
                    updated_at = NOW()
                """,
                (work_id, owner_id, source_type, job_id),
            )
            cur.execute(
                "SELECT work_id, owner_id, source_type, job_id, created_at, updated_at FROM package_owners WHERE work_id = %s",
                (work_id,),
            )
            r = cur.fetchone()
            return PackageOwnerRecord(
                work_id=str(r[0]),
                owner_id=str(r[1]),
                source_type=str(r[2]),
                job_id=str(r[3] or ""),
                created_at=_ts_to_epoch(r[4]),
                updated_at=_ts_to_epoch(r[5]),
            )

        return self._run_tx(_op)

    def get_package_owner(self, work_id: str) -> PackageOwnerRecord | None:
        def _op(cur: Any) -> PackageOwnerRecord | None:
            cur.execute(
                "SELECT work_id, owner_id, source_type, job_id, created_at, updated_at FROM package_owners WHERE work_id = %s",
                (work_id,),
            )
            r = cur.fetchone()
            if r is None:
                return None
            return PackageOwnerRecord(
                work_id=str(r[0]),
                owner_id=str(r[1]),
                source_type=str(r[2]),
                job_id=str(r[3] or ""),
                created_at=_ts_to_epoch(r[4]),
                updated_at=_ts_to_epoch(r[5]),
            )

        return self._run_tx(_op)

    def authorize_package_access(self, work_id: str, caller_id: str) -> bool:
        if not caller_id:
            return False
        rec = self.get_package_owner(work_id)
        return rec is not None and hmac.compare_digest(rec.owner_id, caller_id)

    # --- Cuotas ---
    def get_quota(self, day: str, scope: str = "server") -> QuotaRecord:
        def _op(cur: Any) -> QuotaRecord:
            cur.execute(
                "SELECT day, scope, requests, prompt_tokens, output_tokens, total_tokens, reserved_tokens, max_tokens, max_requests, updated_at "
                "FROM quota_records WHERE day = %s AND scope = %s",
                (day, scope),
            )
            r = cur.fetchone()
            if r is None:
                return QuotaRecord(day=day, scope=scope)
            return QuotaRecord(
                day=str(r[0]),
                scope=str(r[1]),
                requests=int(r[2]),
                prompt_tokens=int(r[3]),
                output_tokens=int(r[4]),
                total_tokens=int(r[5]),
                reserved_tokens=int(r[6]),
                max_tokens=int(r[7]),
                max_requests=int(r[8]),
                updated_at=_ts_to_epoch(r[9]),
            )

        return self._run_tx(_op)

    def reserve_quota(
        self,
        day: str,
        scope: str,
        estimated_tokens: int,
        *,
        idempotency_key: str | None = None,
        max_tokens: int | None = None,
        max_requests: int | None = None,
    ) -> QuotaReservation:
        est = max(0, int(estimated_tokens))
        init_max_tok = max(1, int(max_tokens)) if max_tokens is not None else 800_000
        init_max_req = max(1, int(max_requests)) if max_requests is not None else 200

        def _op(cur: Any) -> QuotaReservation:
            # 1. Serializar por (day, scope) ANTES de comprobar idempotency_key para evitar carrera 23505 en PostgreSQL real
            cur.execute(
                "INSERT INTO quota_records (day, scope, max_tokens, max_requests, updated_at) "
                "VALUES (%s, %s, %s, %s, NOW()) ON CONFLICT (day, scope) DO NOTHING",
                (day, scope, init_max_tok, init_max_req),
            )
            cur.execute(
                "SELECT requests, total_tokens, reserved_tokens, max_tokens, max_requests "
                "FROM quota_records WHERE day = %s AND scope = %s FOR UPDATE",
                (day, scope),
            )
            row = cur.fetchone()

            if idempotency_key:
                cur.execute(
                    "SELECT reservation_id, day, scope, estimated_tokens, created_at "
                    "FROM quota_reservations WHERE idempotency_key = %s",
                    (idempotency_key,),
                )
                ex = cur.fetchone()
                if ex is not None:
                    return QuotaReservation(
                        reservation_id=str(ex[0]),
                        day=str(ex[1]),
                        scope=str(ex[2]),
                        estimated_tokens=int(ex[3]),
                        created_at=_ts_to_epoch(ex[4]),
                    )

            q_req, q_tot, q_res, q_max_tok, q_max_req = int(row[0]), int(row[1]), int(row[2]), int(row[3]), int(row[4])
            eff_max_tok = max(1, int(max_tokens)) if max_tokens is not None else q_max_tok
            eff_max_req = max(1, int(max_requests)) if max_requests is not None else q_max_req
            if q_req >= eff_max_req or (q_tot + q_res + est) > eff_max_tok:
                raise StateRepositoryError(
                    f"Cuota insuficiente para {scope} en {day}: usados={q_tot}, reservados={q_res}, límite={eff_max_tok}."
                )
            res_id = uuid.uuid4().hex
            cur.execute(
                """
                INSERT INTO quota_reservations (reservation_id, idempotency_key, day, scope, estimated_tokens, status, created_at)
                VALUES (%s, %s, %s, %s, %s, 'RESERVED', NOW())
                ON CONFLICT (idempotency_key) DO NOTHING
                """,
                (res_id, idempotency_key, day, scope, est),
            )
            if idempotency_key and int(getattr(cur, "rowcount", 1)) == 0:
                cur.execute(
                    "SELECT reservation_id, day, scope, estimated_tokens, created_at "
                    "FROM quota_reservations WHERE idempotency_key = %s",
                    (idempotency_key,),
                )
                ex = cur.fetchone()
                if ex is not None:
                    return QuotaReservation(
                        reservation_id=str(ex[0]),
                        day=str(ex[1]),
                        scope=str(ex[2]),
                        estimated_tokens=int(ex[3]),
                        created_at=_ts_to_epoch(ex[4]),
                    )
            cur.execute(
                "UPDATE quota_records SET reserved_tokens = reserved_tokens + %s, updated_at = NOW() WHERE day = %s AND scope = %s",
                (est, day, scope),
            )
            return QuotaReservation(reservation_id=res_id, day=day, scope=scope, estimated_tokens=est)

        return self._run_tx(_op)

    def commit_quota(
        self,
        reservation_id: str,
        *,
        prompt_tokens: int,
        output_tokens: int,
        total_tokens: int,
    ) -> QuotaRecord:
        def _op(cur: Any) -> QuotaRecord:
            cur.execute(
                "SELECT day, scope, estimated_tokens, status FROM quota_reservations WHERE reservation_id = %s FOR UPDATE",
                (reservation_id,),
            )
            r = cur.fetchone()
            if r is None or str(r[3]) != "RESERVED":
                raise KeyError(f"Reserva de cuota '{reservation_id}' no encontrada o ya procesada.")
            day, scope, est = str(r[0]), str(r[1]), int(r[2])
            eff_total = total_tokens if total_tokens > 0 else (max(0, prompt_tokens) + max(0, output_tokens))
            cur.execute(
                "UPDATE quota_reservations SET status = 'COMMITTED', released_at = NOW() WHERE reservation_id = %s",
                (reservation_id,),
            )
            cur.execute(
                """
                UPDATE quota_records
                SET requests = requests + 1,
                    prompt_tokens = prompt_tokens + %s,
                    output_tokens = output_tokens + %s,
                    total_tokens = total_tokens + %s,
                    reserved_tokens = GREATEST(0, reserved_tokens - %s),
                    updated_at = NOW()
                WHERE day = %s AND scope = %s
                """,
                (max(0, prompt_tokens), max(0, output_tokens), max(0, eff_total), est, day, scope),
            )
            cur.execute(
                "SELECT day, scope, requests, prompt_tokens, output_tokens, total_tokens, reserved_tokens, max_tokens, max_requests, updated_at "
                "FROM quota_records WHERE day = %s AND scope = %s",
                (day, scope),
            )
            q = cur.fetchone()
            return QuotaRecord(
                day=str(q[0]),
                scope=str(q[1]),
                requests=int(q[2]),
                prompt_tokens=int(q[3]),
                output_tokens=int(q[4]),
                total_tokens=int(q[5]),
                reserved_tokens=int(q[6]),
                max_tokens=int(q[7]),
                max_requests=int(q[8]),
                updated_at=_ts_to_epoch(q[9]),
            )

        return self._run_tx(_op)

    def release_quota(self, reservation_id: str) -> bool:
        def _op(cur: Any) -> bool:
            cur.execute(
                "SELECT day, scope, estimated_tokens, status FROM quota_reservations WHERE reservation_id = %s FOR UPDATE",
                (reservation_id,),
            )
            r = cur.fetchone()
            if r is None or str(r[3]) != "RESERVED":
                return False
            day, scope, est = str(r[0]), str(r[1]), int(r[2])
            cur.execute(
                "UPDATE quota_reservations SET status = 'RELEASED', released_at = NOW() WHERE reservation_id = %s",
                (reservation_id,),
            )
            cur.execute(
                "UPDATE quota_records SET reserved_tokens = GREATEST(0, reserved_tokens - %s), updated_at = NOW() "
                "WHERE day = %s AND scope = %s",
                (est, day, scope),
            )
            return True

        return bool(self._run_tx(_op))

    def expire_stale_quota_reservations(
        self,
        *,
        max_age_sec: float = 1800.0,
        now_ts: float | None = None,
    ) -> int:
        cutoff_dt = _epoch_to_dt((float(now_ts) if now_ts is not None else time.time()) - max(0.0, float(max_age_sec)))

        def _op(cur: Any) -> int:
            cur.execute(
                "SELECT reservation_id, day, scope, estimated_tokens "
                "FROM quota_reservations WHERE status = 'RESERVED' AND created_at <= %s FOR UPDATE",
                (cutoff_dt,),
            )
            rows = cur.fetchall() or []
            if not rows:
                return 0
            for r in rows:
                rid, day, scope, est = str(r[0]), str(r[1]), str(r[2]), int(r[3])
                cur.execute(
                    "UPDATE quota_reservations SET status = 'EXPIRED', released_at = NOW() WHERE reservation_id = %s",
                    (rid,),
                )
                cur.execute(
                    "UPDATE quota_records SET reserved_tokens = GREATEST(0, reserved_tokens - %s), updated_at = NOW() "
                    "WHERE day = %s AND scope = %s",
                    (est, day, scope),
                )
            return len(rows)

        return int(self._run_tx(_op))

    # --- Concurrencia (delegada a LeaseCoordinator local hasta Fase 3.5F) y checkpoints autoritativos ---
    def acquire_job_lease(
        self,
        job_id: str,
        worker_id: str,
        *,
        ttl_sec: float | None = None,
        now_ts: float | None = None,
    ) -> LeaseAcquisitionResult:
        return self.leases.acquire(job_id, worker_id, ttl_sec=ttl_sec, now_ts=now_ts)

    def renew_job_lease(
        self,
        job_id: str,
        worker_id: str,
        lease_id: str,
        fencing_token: FencingToken,
        *,
        ttl_sec: float | None = None,
        now_ts: float | None = None,
    ) -> LeaseAcquisitionResult:
        return self.leases.renew(job_id, worker_id, lease_id, fencing_token, ttl_sec=ttl_sec, now_ts=now_ts)

    def release_job_lease(
        self,
        job_id: str,
        worker_id: str,
        lease_id: str,
        fencing_token: FencingToken,
    ) -> bool:
        return self.leases.release(job_id, worker_id, lease_id, fencing_token)

    def validate_fencing_token(self, job_id: str, fencing_token: FencingToken) -> bool:
        current = self.leases.current_fencing_token(job_id)
        return current > 0 and fencing_token == current

    def commit_checkpoint_reference(
        self,
        ref: CheckpointReference,
        *,
        worker_id: str | None = None,
        lease_id: str | None = None,
        now_ts: float | None = None,
    ) -> CheckpointReference:
        def _op(cur: Any) -> CheckpointReference:
            self._assert_fencing_in_tx(
                cur,
                ref.job_id,
                ref.fencing_token,
                worker_id=worker_id,
                lease_id=lease_id,
                now_ts=now_ts,
            )
            cur.execute("SELECT state FROM jobs WHERE job_id = %s FOR UPDATE", (ref.job_id,))
            jrow = cur.fetchone()
            if jrow is not None and str(jrow[0]) in (DurableJobState.CANCELLED.value, DurableJobState.COMPLETED.value):
                raise InvalidStateTransitionError(
                    f"No se puede registrar checkpoint para trabajo '{ref.job_id}' en estado terminal {jrow[0]}."
                )

            cur.execute(
                "SELECT block_id, fencing_token, sha256, size_bytes, object_key, params_fingerprint, proxy_sha256, committed_at "
                "FROM checkpoint_references WHERE job_id = %s AND block_index = %s FOR UPDATE",
                (ref.job_id, ref.block_index),
            )
            existing = cur.fetchone()
            if existing is not None:
                ex_ft = int(existing[1])
                if ex_ft > ref.fencing_token:
                    raise FencingTokenMismatchError(
                        f"Checkpoint de generación antigua rechazado: bloque {ref.block_index} "
                        f"(recibido={ref.fencing_token} < existente={ex_ft})."
                    )
                if str(existing[0]) == ref.block_id and str(existing[2]) == ref.sha256:
                    return CheckpointReference(
                        block_id=str(existing[0]),
                        job_id=ref.job_id,
                        work_id=ref.work_id,
                        block_index=ref.block_index,
                        object_key=str(existing[4]),
                        fencing_token=ex_ft,
                        params_fingerprint=str(existing[5]),
                        proxy_sha256=str(existing[6]),
                        sha256=str(existing[2]),
                        size_bytes=int(existing[3] or 0),
                        committed_at=_ts_to_epoch(existing[7]),
                    )

            cur.execute(
                """
                INSERT INTO checkpoint_references (
                    job_id, block_index, block_id, work_id, object_key, fencing_token, generation,
                    params_fingerprint, proxy_sha256, sha256, size_bytes, committed_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (job_id, block_index) DO UPDATE SET
                    block_id = EXCLUDED.block_id,
                    work_id = EXCLUDED.work_id,
                    object_key = EXCLUDED.object_key,
                    fencing_token = EXCLUDED.fencing_token,
                    generation = EXCLUDED.generation,
                    params_fingerprint = EXCLUDED.params_fingerprint,
                    proxy_sha256 = EXCLUDED.proxy_sha256,
                    sha256 = EXCLUDED.sha256,
                    size_bytes = EXCLUDED.size_bytes,
                    committed_at = NOW()
                """,
                (
                    ref.job_id,
                    ref.block_index,
                    ref.block_id,
                    ref.work_id,
                    ref.object_key,
                    ref.fencing_token,
                    ref.fencing_token,
                    ref.params_fingerprint,
                    ref.proxy_sha256,
                    ref.sha256,
                    max(0, int(ref.size_bytes)),
                ),
            )
            return ref

        return self._run_tx(_op)

    def list_checkpoint_references(self, job_id: str) -> list[CheckpointReference]:
        def _op(cur: Any) -> list[CheckpointReference]:
            cur.execute(
                "SELECT block_id, job_id, work_id, block_index, object_key, fencing_token, params_fingerprint, proxy_sha256, sha256, size_bytes, committed_at "
                "FROM checkpoint_references WHERE job_id = %s ORDER BY block_index ASC",
                (job_id,),
            )
            return [
                CheckpointReference(
                    block_id=str(r[0]),
                    job_id=str(r[1]),
                    work_id=str(r[2]),
                    block_index=int(r[3]),
                    object_key=str(r[4]),
                    fencing_token=int(r[5]),
                    params_fingerprint=str(r[6] or ""),
                    proxy_sha256=str(r[7] or ""),
                    sha256=str(r[8] or ""),
                    size_bytes=int(r[9] or 0),
                    committed_at=_ts_to_epoch(r[10]),
                )
                for r in (cur.fetchall() or [])
            ]

        return self._run_tx(_op)


def create_state_repository(
    *,
    job_store: DurableJobStore,
    lease_coordinator: LeaseCoordinator,
    db_path_provider: Path | str | Callable[[], Path] | None = None,
    backend_override: str | None = None,
    env: dict[str, str] | None = None,
    pg_connection_factory: Callable[[], Any] | None = None,
) -> tuple[StateRepository, str]:
    """Factory explícita de `StateRepository` (Fase 3.5E).

    - Por defecto (`SONORA_STATE_BACKEND` ausente o `"local"`): SIEMPRE usa `LocalStateRepository`.
      La presencia de `DATABASE_URL` o `SONORA_POSTGRES_DSN` jamás activa PostgreSQL automáticamente.
    - Solo si `SONORA_STATE_BACKEND="postgres"` (o `backend_override="postgres"`):
      valida `PostgresConfig.from_env()` y construye `PostgresStateRepository`.
      Si falla la configuración/inicialización, falla explícitamente SIN fallback silencioso a SQLite.
    """
    src = env if env is not None else os.environ
    mode = (backend_override if backend_override is not None else (src.get("SONORA_STATE_BACKEND") or "local")).strip().lower()
    if mode in ("", "local"):
        return LocalStateRepository(job_store, lease_coordinator, db_path_provider=db_path_provider), "local"
    if mode == "postgres":
        cfg = PostgresConfig.from_env(src)
        shared_cm = getattr(lease_coordinator, "_conn_manager", None)
        repo = PostgresStateRepository(
            cfg,
            lease_coordinator=lease_coordinator,
            connection_factory=pg_connection_factory,
            connection_manager=shared_cm if isinstance(shared_cm, PostgresConnectionManager) else None,
        )
        return repo, "postgres"
    raise StateRepositoryConfigurationError(
        f"SONORA_STATE_BACKEND inválido: '{mode}'. Valores soportados: 'local', 'postgres'."
    )
