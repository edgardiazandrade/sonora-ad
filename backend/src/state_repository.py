"""Contrato transaccional independiente (`StateRepository`) y adaptador local compatible (Fase 3.5B).

Prepara la migración futura a PostgreSQL sin acoplar la lógica de negocio ni introducir
conexiones externas todavía. Cubre cinco dominios:
1. Trabajos (`DurableJobRecord`, transiciones válidas, deduplicación, recuperación).
2. Credenciales (`ClientCredentialRecord`, HMAC-SHA256 con pepper + migración retrocompatible).
3. Ownership (`PackageOwnerRecord`, autorización de paquetes privados).
4. Cuotas (`QuotaRecord`, reserva/commit/liberación).
5. Concurrencia (`LeaseCoordinator`, `fencing_token`, confirmación autoritativa de checkpoints).

ADVERTENCIA:
`LocalStateRepository` es un adaptador local compatible para desarrollo y pruebas unitarias.
NO sustituye a PostgreSQL en producción multi-instancia.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
import threading
import time
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, Field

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
    Lease,
    LeaseAcquisitionResult,
    LeaseCoordinator,
    LeaseExpiredError,
    LocalLeaseCoordinator,
)


class StateRepositoryError(RuntimeError):
    """Error base del repositorio de estado transaccional."""


class StateRepositoryConfigurationError(StateRepositoryError):
    """Configuración faltante o inválida del repositorio de estado."""


class StateRepositoryUnavailableError(StateRepositoryError):
    """Indica indisponibilidad temporal de la base de datos (no debe generar un client_id nuevo)."""


class InvalidStateTransitionError(ValueError):
    """Indica una transición de estado no permitida por la máquina de estados."""


ALLOWED_JOB_STATE_TRANSITIONS: dict[DurableJobState, frozenset[DurableJobState]] = {
    DurableJobState.CREATED: frozenset({DurableJobState.UPLOADING, DurableJobState.UPLOADED, DurableJobState.QUEUED, DurableJobState.FAILED, DurableJobState.CANCELLED}),
    DurableJobState.UPLOADING: frozenset({DurableJobState.UPLOADED, DurableJobState.RECOVERABLE, DurableJobState.FAILED, DurableJobState.CANCELLED}),
    DurableJobState.UPLOADED: frozenset({DurableJobState.UPLOADED, DurableJobState.QUEUED, DurableJobState.PREPARING_MEDIA, DurableJobState.ANALYZING, DurableJobState.RECOVERABLE, DurableJobState.FAILED, DurableJobState.CANCELLED}),
    DurableJobState.QUEUED: frozenset({DurableJobState.QUEUED, DurableJobState.PREPARING_MEDIA, DurableJobState.ANALYZING, DurableJobState.RECOVERABLE, DurableJobState.FAILED, DurableJobState.CANCELLED}),
    DurableJobState.PREPARING_MEDIA: frozenset({DurableJobState.PREPARING_MEDIA, DurableJobState.ANALYZING, DurableJobState.RECOVERABLE, DurableJobState.FAILED, DurableJobState.CANCELLED}),
    DurableJobState.ANALYZING: frozenset({DurableJobState.ANALYZING, DurableJobState.BLOCK_COMPLETED, DurableJobState.GENERATING_SCRIPT, DurableJobState.GENERATING_MANIFEST, DurableJobState.RECOVERABLE, DurableJobState.FAILED, DurableJobState.CANCELLED}),
    DurableJobState.BLOCK_COMPLETED: frozenset({DurableJobState.ANALYZING, DurableJobState.BLOCK_COMPLETED, DurableJobState.GENERATING_SCRIPT, DurableJobState.GENERATING_MANIFEST, DurableJobState.RECOVERABLE, DurableJobState.FAILED, DurableJobState.CANCELLED}),
    DurableJobState.GENERATING_SCRIPT: frozenset({DurableJobState.ANALYZING, DurableJobState.GENERATING_MANIFEST, DurableJobState.RECOVERABLE, DurableJobState.FAILED, DurableJobState.CANCELLED}),
    DurableJobState.GENERATING_MANIFEST: frozenset({DurableJobState.ANALYZING, DurableJobState.GENERATING_MANIFEST, DurableJobState.COMPLETED, DurableJobState.RECOVERABLE, DurableJobState.FAILED, DurableJobState.CANCELLED}),
    DurableJobState.RECOVERABLE: frozenset({DurableJobState.RECOVERABLE, DurableJobState.QUEUED, DurableJobState.ANALYZING, DurableJobState.FAILED, DurableJobState.CANCELLED}),
    DurableJobState.COMPLETED: frozenset({DurableJobState.COMPLETED}),
    DurableJobState.FAILED: frozenset({DurableJobState.FAILED}),
    DurableJobState.CANCELLED: frozenset({DurableJobState.CANCELLED}),
}


def validate_job_state_transition(current: DurableJobState, target: DurableJobState) -> None:
    allowed = ALLOWED_JOB_STATE_TRANSITIONS.get(current, frozenset())
    if target not in allowed:
        raise InvalidStateTransitionError(
            f"Transición ilegal de estado de trabajo: {current.value} -> {target.value}."
        )


def hash_client_secret(secret: str, *, pepper: str | None = None) -> tuple[str, str]:
    """Calcula el hash seguro del secreto del cliente (HMAC-SHA256 con pepper si existe, nunca texto plano)."""
    eff_pepper = (pepper if pepper is not None else (os.getenv("SONORA_AUTH_PEPPER") or "")).strip()
    if eff_pepper:
        digest = hmac.new(eff_pepper.encode("utf-8"), secret.encode("utf-8"), hashlib.sha256).hexdigest()
        return digest, "hmac-sha256-v1"
    digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()
    return digest, "sha256-legacy"


def verify_client_secret_hash(
    secret: str,
    stored_hash: str,
    hash_scheme: str = "hmac-sha256-v1",
    *,
    pepper: str | None = None,
) -> bool:
    """Verifica el secreto en tiempo constante soportando migración desde `sha256-legacy`."""
    if not secret or not stored_hash:
        return False
    if hash_scheme == "sha256-legacy":
        cand = hashlib.sha256(secret.encode("utf-8")).hexdigest()
        return hmac.compare_digest(cand, stored_hash)
    cand, _ = hash_client_secret(secret, pepper=pepper)
    return hmac.compare_digest(cand, stored_hash)


class ClientCredentialRecord(BaseModel):
    """Registro de credencial de instalación (jamás almacena el secreto en texto plano)."""

    client_id: str
    secret_hash: str
    hash_scheme: str = "hmac-sha256-v1"
    secret_version: int = 1
    ip_hash: str = ""
    revoked: bool = False
    revoked_at: float | None = None
    expires_at: float | None = None
    created_at: float = Field(default_factory=time.time)
    last_seen_at: float = Field(default_factory=time.time)


class PackageOwnerRecord(BaseModel):
    work_id: str
    owner_id: str
    source_type: str = "local"
    job_id: str = ""
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)


class CheckpointReference(BaseModel):
    """Referencia autoritativa e inmutable de un checkpoint por generación (`fencing_token`)."""

    block_id: str
    job_id: str
    work_id: str
    block_index: int
    object_key: str
    fencing_token: FencingToken
    params_fingerprint: str
    proxy_sha256: str
    sha256: str = ""
    size_bytes: int = 0
    committed_at: float = Field(default_factory=time.time)


class QuotaRecord(BaseModel):
    day: str
    scope: str
    requests: int = 0
    prompt_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    reserved_tokens: int = 0
    max_tokens: int = 800_000
    max_requests: int = 200
    updated_at: float = Field(default_factory=time.time)


class QuotaReservation(BaseModel):
    reservation_id: str
    day: str
    scope: str
    estimated_tokens: int
    created_at: float = Field(default_factory=time.time)


class StateRepository(ABC):
    """Contrato transaccional completo para trabajos, credenciales, ownership, cuotas y concurrencia."""

    # --- Trabajos ---
    @abstractmethod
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
        ...

    @abstractmethod
    def get_job(self, job_id: str) -> DurableJobRecord | None:
        ...

    @abstractmethod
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
        ...

    def mark_job_completed(
        self,
        job_id: str,
        *,
        manifest_key: str,
        fencing_token: FencingToken,
        worker_id: str | None = None,
        lease_id: str | None = None,
        now_ts: float | None = None,
        completed_blocks: int | None = None,
        progress_message: str = "Guion y manifest.json completados.",
        events_sink: list[dict[str, Any]] | None = None,
    ) -> DurableJobRecord:
        return self.update_job_state(
            job_id,
            DurableJobState.COMPLETED,
            fencing_token=fencing_token,
            worker_id=worker_id,
            lease_id=lease_id,
            now_ts=now_ts,
            manifest_key=manifest_key,
            completed_blocks=completed_blocks,
            progress_percent=100,
            progress_message=progress_message,
            clear_error=True,
            events_sink=events_sink,
        )

    def mark_job_failed(
        self,
        job_id: str,
        *,
        error_report: dict[str, Any],
        progress_message: str,
        fencing_token: FencingToken | None = None,
        worker_id: str | None = None,
        lease_id: str | None = None,
        now_ts: float | None = None,
        events_sink: list[dict[str, Any]] | None = None,
    ) -> DurableJobRecord:
        return self.update_job_state(
            job_id,
            DurableJobState.FAILED,
            fencing_token=fencing_token,
            worker_id=worker_id,
            lease_id=lease_id,
            now_ts=now_ts,
            error_report=error_report,
            progress_message=progress_message,
            events_sink=events_sink,
        )

    def mark_job_recoverable(
        self,
        job_id: str,
        *,
        progress_message: str = "Trabajo recuperable tras interrupción.",
        error_report: dict[str, Any] | None = None,
        fencing_token: FencingToken | None = None,
        worker_id: str | None = None,
        lease_id: str | None = None,
        now_ts: float | None = None,
        events_sink: list[dict[str, Any]] | None = None,
    ) -> DurableJobRecord:
        return self.update_job_state(
            job_id,
            DurableJobState.RECOVERABLE,
            fencing_token=fencing_token,
            worker_id=worker_id,
            lease_id=lease_id,
            now_ts=now_ts,
            error_report=error_report,
            progress_message=progress_message,
            events_sink=events_sink,
        )

    def register_checkpoint(
        self,
        ref: CheckpointReference,
        *,
        worker_id: str | None = None,
        lease_id: str | None = None,
        now_ts: float | None = None,
    ) -> CheckpointReference:
        return self.commit_checkpoint_reference(ref, worker_id=worker_id, lease_id=lease_id, now_ts=now_ts)

    @abstractmethod
    def list_recoverable_jobs(self) -> list[DurableJobRecord]:
        ...

    @abstractmethod
    def update_job_progress(
        self,
        job_id: str,
        *,
        progress_percent: int,
        progress_message: str,
        completed_blocks: int | None = None,
        fencing_token: FencingToken | None = None,
    ) -> DurableJobRecord:
        ...

    @abstractmethod
    def cancel_job(self, job_id: str, *, owner_id: str) -> DurableJobRecord:
        ...

    @abstractmethod
    def find_duplicate_job(
        self,
        *,
        owner_id: str,
        proxy_sha256: str,
        mode: str,
        processing_params: dict[str, Any] | None = None,
    ) -> DurableJobRecord | None:
        ...

    # --- Credenciales ---
    @abstractmethod
    def register_client(
        self,
        *,
        client_id: str,
        client_secret: str,
        ip_hash: str = "",
        expires_at: float | None = None,
    ) -> ClientCredentialRecord:
        ...

    @abstractmethod
    def verify_client_credentials(self, client_id: str, client_secret: str, *, now_ts: float | None = None) -> bool:
        ...

    def verify_client_credentials_status(
        self,
        client_id: str,
        client_secret: str,
        *,
        now_ts: float | None = None,
    ) -> str:
        """Devuelve estado exacto ('ok', 'not_found', 'revoked', 'expired', 'invalid_secret')."""
        return "ok" if self.verify_client_credentials(client_id, client_secret, now_ts=now_ts) else "invalid_secret"

    @abstractmethod
    def revoke_client(self, client_id: str) -> bool:
        ...

    @abstractmethod
    def rotate_client_secret(self, client_id: str, new_secret: str) -> ClientCredentialRecord:
        ...

    @abstractmethod
    def update_client_last_seen(self, client_id: str, *, now_ts: float | None = None) -> None:
        ...

    # --- Ownership ---
    @abstractmethod
    def save_package_owner(
        self,
        work_id: str,
        owner_id: str,
        *,
        source_type: str = "local",
        job_id: str = "",
    ) -> PackageOwnerRecord:
        ...

    @abstractmethod
    def get_package_owner(self, work_id: str) -> PackageOwnerRecord | None:
        ...

    @abstractmethod
    def authorize_package_access(self, work_id: str, caller_id: str) -> bool:
        ...

    # --- Cuotas ---
    @abstractmethod
    def get_quota(self, day: str, scope: str = "server") -> QuotaRecord:
        ...

    @abstractmethod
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
        ...

    @abstractmethod
    def commit_quota(
        self,
        reservation_id: str,
        *,
        prompt_tokens: int,
        output_tokens: int,
        total_tokens: int,
    ) -> QuotaRecord:
        ...

    @abstractmethod
    def release_quota(self, reservation_id: str) -> bool:
        ...

    def expire_stale_quota_reservations(
        self,
        *,
        max_age_sec: float = 1800.0,
        now_ts: float | None = None,
    ) -> int:
        return 0

    # --- Concurrencia y checkpoints autoritativos ---
    @abstractmethod
    def acquire_job_lease(
        self,
        job_id: str,
        worker_id: str,
        *,
        ttl_sec: float | None = None,
        now_ts: float | None = None,
    ) -> LeaseAcquisitionResult:
        ...

    @abstractmethod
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
        ...

    @abstractmethod
    def release_job_lease(
        self,
        job_id: str,
        worker_id: str,
        lease_id: str,
        fencing_token: FencingToken,
    ) -> bool:
        ...

    @abstractmethod
    def validate_fencing_token(self, job_id: str, fencing_token: FencingToken) -> bool:
        ...

    @abstractmethod
    def commit_checkpoint_reference(
        self,
        ref: CheckpointReference,
        *,
        worker_id: str | None = None,
        lease_id: str | None = None,
        now_ts: float | None = None,
    ) -> CheckpointReference:
        ...

    @abstractmethod
    def list_checkpoint_references(self, job_id: str) -> list[CheckpointReference]:
        ...

    def get_checkpoint_reference(self, job_id: str, block_index: int) -> CheckpointReference | None:
        for ref in self.list_checkpoint_references(job_id):
            if ref.block_index == block_index:
                return ref
        return None


class LocalStateRepository(StateRepository):
    """Adaptador local compatible que envuelve `DurableJobStore` y `LeaseCoordinator` (0 red externa).

    Cuando se proporciona `db_path_provider`, persiste `checkpoint_references`, `quota_records`,
    `quota_reservations` y `client_credentials_v2` en la misma base SQLite WAL compartida en disco
    para permitir coordinación real entre procesos locales sin crear una segunda BD paralela.
    """

    def __init__(
        self,
        job_store: DurableJobStore,
        lease_coordinator: LeaseCoordinator | None = None,
        *,
        auth_pepper: str | None = None,
        db_path_provider: Path | str | Callable[[], Path] | None = None,
    ) -> None:
        self.job_store = job_store
        self.leases: LeaseCoordinator = lease_coordinator or LocalLeaseCoordinator()
        self._auth_pepper = auth_pepper
        self._db_path_provider = db_path_provider
        self._lock = threading.RLock()
        self._initialized_dbs: set[str] = set()
        self._credentials: dict[str, ClientCredentialRecord] = {}
        self._quotas: dict[tuple[str, str], QuotaRecord] = {}
        self._reservations: dict[str, QuotaReservation] = {}
        self._reservations_by_key: dict[str, str] = {}
        self._checkpoints: dict[str, dict[int, CheckpointReference]] = {}

    def _resolve_db_path(self) -> Path | None:
        if self._db_path_provider is None:
            return None
        raw = self._db_path_provider() if callable(self._db_path_provider) else self._db_path_provider
        return Path(raw)

    def _connect_db(self) -> sqlite3.Connection:
        db_path = self._resolve_db_path()
        assert db_path is not None
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), timeout=20.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000;")
        key = str(db_path.resolve())
        with self._lock:
            if key not in self._initialized_dbs:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS checkpoint_references (
                        job_id TEXT NOT NULL,
                        block_index INTEGER NOT NULL,
                        block_id TEXT NOT NULL,
                        work_id TEXT NOT NULL,
                        object_key TEXT NOT NULL,
                        fencing_token INTEGER NOT NULL,
                        params_fingerprint TEXT NOT NULL DEFAULT '',
                        proxy_sha256 TEXT NOT NULL DEFAULT '',
                        sha256 TEXT NOT NULL DEFAULT '',
                        committed_at REAL NOT NULL,
                        PRIMARY KEY (job_id, block_index)
                    );

                    CREATE TABLE IF NOT EXISTS state_quota_records (
                        day TEXT NOT NULL,
                        scope TEXT NOT NULL,
                        requests INTEGER NOT NULL DEFAULT 0,
                        prompt_tokens INTEGER NOT NULL DEFAULT 0,
                        output_tokens INTEGER NOT NULL DEFAULT 0,
                        total_tokens INTEGER NOT NULL DEFAULT 0,
                        reserved_tokens INTEGER NOT NULL DEFAULT 0,
                        max_tokens INTEGER NOT NULL DEFAULT 800000,
                        max_requests INTEGER NOT NULL DEFAULT 200,
                        updated_at REAL NOT NULL,
                        PRIMARY KEY (day, scope)
                    );

                    CREATE TABLE IF NOT EXISTS state_quota_reservations (
                        reservation_id TEXT PRIMARY KEY,
                        idempotency_key TEXT UNIQUE,
                        day TEXT NOT NULL,
                        scope TEXT NOT NULL,
                        estimated_tokens INTEGER NOT NULL,
                        created_at REAL NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS client_credentials_v2 (
                        client_id TEXT PRIMARY KEY,
                        secret_hash TEXT NOT NULL,
                        hash_scheme TEXT NOT NULL DEFAULT 'hmac-sha256-v1',
                        secret_version INTEGER NOT NULL DEFAULT 1,
                        ip_hash TEXT NOT NULL DEFAULT '',
                        revoked INTEGER NOT NULL DEFAULT 0,
                        revoked_at REAL,
                        expires_at REAL,
                        created_at REAL NOT NULL,
                        last_seen_at REAL NOT NULL
                    );
                    """
                )
                self._initialized_dbs.add(key)
        return conn

    def _run_db_tx(self, fn: Callable[[sqlite3.Connection], Any], *, write: bool = True) -> Any:
        last_exc: Exception | None = None
        for attempt in range(12):
            conn: sqlite3.Connection | None = None
            try:
                conn = self._connect_db()
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                res = fn(conn)
                if write:
                    conn.execute("COMMIT")
                return res
            except sqlite3.OperationalError as exc:
                last_exc = exc
                if conn is not None:
                    try:
                        if write:
                            conn.execute("ROLLBACK")
                    except Exception:
                        pass
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    time.sleep(0.02 * (attempt + 1))
                    continue
                raise StateRepositoryUnavailableError(f"Error SQLite en StateRepository: {exc}") from exc
            except Exception:
                if conn is not None:
                    try:
                        if write:
                            conn.execute("ROLLBACK")
                    except Exception:
                        pass
                raise
            finally:
                if conn is not None:
                    conn.close()
        raise StateRepositoryUnavailableError(f"Base de datos ocupada tras reintentos: {last_exc}")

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
        return self.job_store.create_or_get_job(
            job_id=job_id,
            work_id=work_id,
            owner_id=owner_id,
            source_kind=source_kind,
            mode=mode,
            original_filename=original_filename,
            proxy_sha256=proxy_sha256,
            processing_params=processing_params,
            total_blocks=total_blocks,
            ttl_sec=ttl_sec,
        )

    def get_job(self, job_id: str) -> DurableJobRecord | None:
        return self.job_store.get_job(job_id)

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
        with self._lock:
            self._assert_fencing_token(
                job_id,
                fencing_token,
                worker_id=worker_id,
                lease_id=lease_id,
                now_ts=now_ts,
            )
            current = self.job_store.get_job(job_id)
            if current is None:
                raise KeyError(f"Trabajo '{job_id}' no encontrado.")
            validate_job_state_transition(current.state, new_state)
            return self.job_store.transition_state(
                job_id,
                new_state,
                expected_version=expected_version,
                progress_percent=progress_percent,
                progress_message=progress_message,
                total_blocks=total_blocks,
                completed_blocks=completed_blocks,
                proxy_sha256=proxy_sha256,
                proxy_key=proxy_key,
                manifest_key=manifest_key,
                identification_key=identification_key,
                identification=identification,
                planned_blocks=planned_blocks,
                error_report=error_report,
                clear_error=clear_error,
                events_sink=events_sink,
            )

    def list_recoverable_jobs(self) -> list[DurableJobRecord]:
        return [
            rec
            for rec in self.job_store.list_jobs()
            if rec.state == DurableJobState.RECOVERABLE or rec.state in INTERRUPTED_ACTIVE_STATES
        ]

    def update_job_progress(
        self,
        job_id: str,
        *,
        progress_percent: int,
        progress_message: str,
        completed_blocks: int | None = None,
        fencing_token: FencingToken | None = None,
    ) -> DurableJobRecord:
        with self._lock:
            self._assert_fencing_token(job_id, fencing_token)
            current = self.job_store.get_job(job_id)
            if current is None:
                raise KeyError(f"Trabajo '{job_id}' no encontrado.")
            return self.job_store.transition_state(
                job_id,
                current.state,
                progress_percent=progress_percent,
                progress_message=progress_message,
                completed_blocks=completed_blocks,
            )

    def cancel_job(self, job_id: str, *, owner_id: str) -> DurableJobRecord:
        with self._lock:
            current = self.job_store.get_job(job_id)
            if current is None:
                raise KeyError(f"Trabajo '{job_id}' no encontrado.")
            if current.owner_id != owner_id:
                raise PermissionError(f"El usuario '{owner_id}' no es propietario del trabajo '{job_id}'.")
            validate_job_state_transition(current.state, DurableJobState.CANCELLED)
            return self.job_store.transition_state(
                job_id,
                DurableJobState.CANCELLED,
                progress_message="Trabajo cancelado por el usuario.",
            )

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
        for rec in self.job_store.list_jobs():
            if (
                rec.owner_id == owner_id
                and rec.proxy_sha256 == proxy_sha256
                and DurableJobStore._extract_dedup_config(rec.mode, rec.processing_params) == target_cfg
                and rec.state not in (DurableJobState.FAILED, DurableJobState.CANCELLED)
            ):
                return rec
        return None

    # --- Credenciales ---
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
        secret_hash, scheme = hash_client_secret(client_secret, pepper=self._auth_pepper)
        now = time.time()
        rec = ClientCredentialRecord(
            client_id=client_id,
            secret_hash=secret_hash,
            hash_scheme=scheme,
            secret_version=1,
            ip_hash=ip_hash,
            revoked=False,
            expires_at=expires_at,
            created_at=now,
            last_seen_at=now,
        )
        if self._db_path_provider is not None:
            def _op(conn: sqlite3.Connection) -> None:
                conn.execute(
                    """
                    INSERT INTO client_credentials_v2
                    (client_id, secret_hash, hash_scheme, secret_version, ip_hash, revoked, revoked_at, expires_at, created_at, last_seen_at)
                    VALUES (?, ?, ?, ?, ?, 0, NULL, ?, ?, ?)
                    ON CONFLICT(client_id) DO UPDATE SET
                        secret_hash = excluded.secret_hash,
                        hash_scheme = excluded.hash_scheme,
                        secret_version = excluded.secret_version,
                        ip_hash = excluded.ip_hash,
                        revoked = 0,
                        revoked_at = NULL,
                        expires_at = excluded.expires_at,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (client_id, secret_hash, scheme, 1, ip_hash, expires_at, now, now),
                )
            self._run_db_tx(_op, write=True)
            return rec
        with self._lock:
            self._credentials[client_id] = rec
        return rec

    def _get_client_record(self, client_id: str) -> ClientCredentialRecord | None:
        if self._db_path_provider is not None:
            def _op(conn: sqlite3.Connection) -> ClientCredentialRecord | None:
                row = conn.execute(
                    "SELECT client_id, secret_hash, hash_scheme, secret_version, ip_hash, revoked, revoked_at, expires_at, created_at, last_seen_at "
                    "FROM client_credentials_v2 WHERE client_id = ?",
                    (client_id,),
                ).fetchone()
                if row is None:
                    return None
                return ClientCredentialRecord(
                    client_id=str(row["client_id"]),
                    secret_hash=str(row["secret_hash"]),
                    hash_scheme=str(row["hash_scheme"]),
                    secret_version=int(row["secret_version"]),
                    ip_hash=str(row["ip_hash"]),
                    revoked=bool(row["revoked"]),
                    revoked_at=float(row["revoked_at"]) if row["revoked_at"] is not None else None,
                    expires_at=float(row["expires_at"]) if row["expires_at"] is not None else None,
                    created_at=float(row["created_at"]),
                    last_seen_at=float(row["last_seen_at"]),
                )
            return self._run_db_tx(_op, write=False)
        with self._lock:
            return self._credentials.get(client_id)

    def verify_client_credentials_status(
        self,
        client_id: str,
        client_secret: str,
        *,
        now_ts: float | None = None,
    ) -> str:
        now = float(now_ts) if now_ts is not None else time.time()
        rec = self._get_client_record(client_id)
        if rec is None:
            return "not_found"
        if rec.revoked:
            return "revoked"
        if rec.expires_at is not None and now >= rec.expires_at:
            return "expired"
        ok = verify_client_secret_hash(
            client_secret,
            rec.secret_hash,
            rec.hash_scheme,
            pepper=self._auth_pepper,
        )
        if not ok:
            return "invalid_secret"
        self.update_client_last_seen(client_id, now_ts=now)
        return "ok"

    def verify_client_credentials(self, client_id: str, client_secret: str, *, now_ts: float | None = None) -> bool:
        return self.verify_client_credentials_status(client_id, client_secret, now_ts=now_ts) == "ok"

    def revoke_client(self, client_id: str) -> bool:
        if self._db_path_provider is not None:
            def _op(conn: sqlite3.Connection) -> bool:
                cur = conn.execute(
                    "UPDATE client_credentials_v2 SET revoked = 1, revoked_at = ? WHERE client_id = ?",
                    (time.time(), client_id),
                )
                return cur.rowcount > 0
            return bool(self._run_db_tx(_op, write=True))
        with self._lock:
            rec = self._credentials.get(client_id)
            if rec is None:
                return False
            self._credentials[client_id] = rec.model_copy(update={"revoked": True, "revoked_at": time.time()})
            return True

    def rotate_client_secret(self, client_id: str, new_secret: str) -> ClientCredentialRecord:
        if not new_secret:
            raise ValueError("El nuevo secreto no puede estar vacío.")
        if self._db_path_provider is not None:
            rec = self._get_client_record(client_id)
            if rec is None:
                raise KeyError(f"Cliente '{client_id}' no registrado.")
            if rec.revoked:
                raise PermissionError(f"Cliente '{client_id}' revocado; no se puede rotar secreto.")
            secret_hash, scheme = hash_client_secret(new_secret, pepper=self._auth_pepper)
            now = time.time()
            new_ver = rec.secret_version + 1
            def _op(conn: sqlite3.Connection) -> None:
                conn.execute(
                    "UPDATE client_credentials_v2 SET secret_hash = ?, hash_scheme = ?, secret_version = ?, last_seen_at = ? WHERE client_id = ?",
                    (secret_hash, scheme, new_ver, now, client_id),
                )
            self._run_db_tx(_op, write=True)
            return rec.model_copy(
                update={
                    "secret_hash": secret_hash,
                    "hash_scheme": scheme,
                    "secret_version": new_ver,
                    "last_seen_at": now,
                }
            )
        with self._lock:
            rec = self._credentials.get(client_id)
            if rec is None:
                raise KeyError(f"Cliente '{client_id}' no registrado.")
            if rec.revoked:
                raise PermissionError(f"Cliente '{client_id}' revocado; no se puede rotar secreto.")
            secret_hash, scheme = hash_client_secret(new_secret, pepper=self._auth_pepper)
            updated = rec.model_copy(
                update={
                    "secret_hash": secret_hash,
                    "hash_scheme": scheme,
                    "secret_version": rec.secret_version + 1,
                    "last_seen_at": time.time(),
                }
            )
            self._credentials[client_id] = updated
            return updated

    def update_client_last_seen(self, client_id: str, *, now_ts: float | None = None) -> None:
        now = float(now_ts) if now_ts is not None else time.time()
        if self._db_path_provider is not None:
            def _op(conn: sqlite3.Connection) -> None:
                conn.execute(
                    "UPDATE client_credentials_v2 SET last_seen_at = ? WHERE client_id = ?",
                    (now, client_id),
                )
            self._run_db_tx(_op, write=True)
            return
        with self._lock:
            rec = self._credentials.get(client_id)
            if rec is not None:
                self._credentials[client_id] = rec.model_copy(update={"last_seen_at": now})

    # --- Ownership ---
    def save_package_owner(
        self,
        work_id: str,
        owner_id: str,
        *,
        source_type: str = "local",
        job_id: str = "",
    ) -> PackageOwnerRecord:
        self.job_store.save_package_owner(work_id, owner_id, source_type=source_type, job_id=job_id)
        now = time.time()
        return PackageOwnerRecord(
            work_id=work_id,
            owner_id=owner_id,
            source_type=source_type,
            job_id=job_id,
            created_at=now,
            updated_at=now,
        )

    def get_package_owner(self, work_id: str) -> PackageOwnerRecord | None:
        raw = self.job_store.get_package_owner(work_id)
        if not raw or not raw.get("owner_id"):
            return None
        return PackageOwnerRecord(
            work_id=str(raw.get("work_id") or work_id),
            owner_id=str(raw["owner_id"]),
            source_type=str(raw.get("source_type") or "local"),
            job_id=str(raw.get("job_id") or ""),
            updated_at=float(raw.get("updated_at") or time.time()),
        )

    def authorize_package_access(self, work_id: str, caller_id: str) -> bool:
        if not caller_id:
            return False
        rec = self.get_package_owner(work_id)
        return rec is not None and hmac.compare_digest(rec.owner_id, caller_id)

    # --- Cuotas ---
    def get_quota(self, day: str, scope: str = "server") -> QuotaRecord:
        if self._db_path_provider is not None:
            def _op(conn: sqlite3.Connection) -> QuotaRecord:
                row = conn.execute(
                    "SELECT day, scope, requests, prompt_tokens, output_tokens, total_tokens, reserved_tokens, max_tokens, max_requests, updated_at "
                    "FROM state_quota_records WHERE day = ? AND scope = ?",
                    (day, scope),
                ).fetchone()
                if row is None:
                    return QuotaRecord(day=day, scope=scope)
                return QuotaRecord(
                    day=str(row["day"]),
                    scope=str(row["scope"]),
                    requests=int(row["requests"]),
                    prompt_tokens=int(row["prompt_tokens"]),
                    output_tokens=int(row["output_tokens"]),
                    total_tokens=int(row["total_tokens"]),
                    reserved_tokens=int(row["reserved_tokens"]),
                    max_tokens=int(row["max_tokens"]),
                    max_requests=int(row["max_requests"]),
                    updated_at=float(row["updated_at"]),
                )
            return self._run_db_tx(_op, write=False)
        with self._lock:
            rec = self._quotas.get((day, scope))
            if rec is None:
                rec = QuotaRecord(day=day, scope=scope)
                self._quotas[(day, scope)] = rec
            return rec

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
        if self._db_path_provider is not None:
            def _op(conn: sqlite3.Connection) -> QuotaReservation:
                if idempotency_key:
                    existing = conn.execute(
                        "SELECT reservation_id, day, scope, estimated_tokens, created_at "
                        "FROM state_quota_reservations WHERE idempotency_key = ?",
                        (idempotency_key,),
                    ).fetchone()
                    if existing is not None:
                        return QuotaReservation(
                            reservation_id=str(existing["reservation_id"]),
                            day=str(existing["day"]),
                            scope=str(existing["scope"]),
                            estimated_tokens=int(existing["estimated_tokens"]),
                            created_at=float(existing["created_at"]),
                        )
                row = conn.execute(
                    "SELECT requests, total_tokens, reserved_tokens, max_tokens, max_requests "
                    "FROM state_quota_records WHERE day = ? AND scope = ?",
                    (day, scope),
                ).fetchone()
                now = time.time()
                if row is None:
                    q_req, q_tot, q_res = 0, 0, 0
                    q_max_tok = max(1, int(max_tokens)) if max_tokens is not None else 800_000
                    q_max_req = max(1, int(max_requests)) if max_requests is not None else 200
                    conn.execute(
                        "INSERT INTO state_quota_records (day, scope, max_tokens, max_requests, updated_at) VALUES (?, ?, ?, ?, ?)",
                        (day, scope, q_max_tok, q_max_req, now),
                    )
                else:
                    q_req = int(row["requests"])
                    q_tot = int(row["total_tokens"])
                    q_res = int(row["reserved_tokens"])
                    q_max_tok = max(1, int(max_tokens)) if max_tokens is not None else int(row["max_tokens"])
                    q_max_req = max(1, int(max_requests)) if max_requests is not None else int(row["max_requests"])
                if q_req >= q_max_req or (q_tot + q_res + est) > q_max_tok:
                    raise StateRepositoryError(
                        f"Cuota insuficiente para {scope} en {day}: usados={q_tot}, reservados={q_res}, límite={q_max_tok}."
                    )
                res = QuotaReservation(
                    reservation_id=uuid.uuid4().hex,
                    day=day,
                    scope=scope,
                    estimated_tokens=est,
                    created_at=now,
                )
                conn.execute(
                    "INSERT INTO state_quota_reservations (reservation_id, idempotency_key, day, scope, estimated_tokens, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (res.reservation_id, idempotency_key, day, scope, est, now),
                )
                conn.execute(
                    "UPDATE state_quota_records SET reserved_tokens = reserved_tokens + ?, updated_at = ? WHERE day = ? AND scope = ?",
                    (est, now, day, scope),
                )
                return res
            return self._run_db_tx(_op, write=True)

        with self._lock:
            if idempotency_key and idempotency_key in self._reservations_by_key:
                existing_id = self._reservations_by_key[idempotency_key]
                existing_res = self._reservations.get(existing_id)
                if existing_res is not None:
                    return existing_res
            q = self.get_quota(day, scope)
            eff_max_tok = max(1, int(max_tokens)) if max_tokens is not None else q.max_tokens
            eff_max_req = max(1, int(max_requests)) if max_requests is not None else q.max_requests
            if q.requests >= eff_max_req or (q.total_tokens + q.reserved_tokens + est) > eff_max_tok:
                raise StateRepositoryError(
                    f"Cuota insuficiente para {scope} en {day}: usados={q.total_tokens}, reservados={q.reserved_tokens}, límite={eff_max_tok}."
                )
            res = QuotaReservation(
                reservation_id=uuid.uuid4().hex,
                day=day,
                scope=scope,
                estimated_tokens=est,
            )
            self._reservations[res.reservation_id] = res
            if idempotency_key:
                self._reservations_by_key[idempotency_key] = res.reservation_id
            self._quotas[(day, scope)] = q.model_copy(
                update={
                    "reserved_tokens": q.reserved_tokens + est,
                    "max_tokens": eff_max_tok,
                    "max_requests": eff_max_req,
                    "updated_at": time.time(),
                }
            )
            return res

    def commit_quota(
        self,
        reservation_id: str,
        *,
        prompt_tokens: int,
        output_tokens: int,
        total_tokens: int,
    ) -> QuotaRecord:
        if self._db_path_provider is not None:
            def _op(conn: sqlite3.Connection) -> QuotaRecord:
                res_row = conn.execute(
                    "SELECT reservation_id, day, scope, estimated_tokens FROM state_quota_reservations WHERE reservation_id = ?",
                    (reservation_id,),
                ).fetchone()
                if res_row is None:
                    raise KeyError(f"Reserva de cuota '{reservation_id}' no encontrada.")
                day = str(res_row["day"])
                scope = str(res_row["scope"])
                est = int(res_row["estimated_tokens"])
                conn.execute("DELETE FROM state_quota_reservations WHERE reservation_id = ?", (reservation_id,))
                eff_total = total_tokens if total_tokens > 0 else (max(0, prompt_tokens) + max(0, output_tokens))
                now = time.time()
                conn.execute(
                    """
                    UPDATE state_quota_records
                    SET requests = requests + 1,
                        prompt_tokens = prompt_tokens + ?,
                        output_tokens = output_tokens + ?,
                        total_tokens = total_tokens + ?,
                        reserved_tokens = MAX(0, reserved_tokens - ?),
                        updated_at = ?
                    WHERE day = ? AND scope = ?
                    """,
                    (max(0, prompt_tokens), max(0, output_tokens), max(0, eff_total), est, now, day, scope),
                )
                row = conn.execute(
                    "SELECT day, scope, requests, prompt_tokens, output_tokens, total_tokens, reserved_tokens, max_tokens, max_requests, updated_at "
                    "FROM state_quota_records WHERE day = ? AND scope = ?",
                    (day, scope),
                ).fetchone()
                return QuotaRecord(
                    day=str(row["day"]),
                    scope=str(row["scope"]),
                    requests=int(row["requests"]),
                    prompt_tokens=int(row["prompt_tokens"]),
                    output_tokens=int(row["output_tokens"]),
                    total_tokens=int(row["total_tokens"]),
                    reserved_tokens=int(row["reserved_tokens"]),
                    max_tokens=int(row["max_tokens"]),
                    max_requests=int(row["max_requests"]),
                    updated_at=float(row["updated_at"]),
                )
            return self._run_db_tx(_op, write=True)

        with self._lock:
            res = self._reservations.pop(reservation_id, None)
            if res is None:
                raise KeyError(f"Reserva de cuota '{reservation_id}' no encontrada.")
            self._reservations_by_key = {k: v for k, v in self._reservations_by_key.items() if v != reservation_id}
            q = self.get_quota(res.day, res.scope)
            eff_total = total_tokens if total_tokens > 0 else (max(0, prompt_tokens) + max(0, output_tokens))
            updated = q.model_copy(
                update={
                    "requests": q.requests + 1,
                    "prompt_tokens": q.prompt_tokens + max(0, prompt_tokens),
                    "output_tokens": q.output_tokens + max(0, output_tokens),
                    "total_tokens": q.total_tokens + max(0, eff_total),
                    "reserved_tokens": max(0, q.reserved_tokens - res.estimated_tokens),
                    "updated_at": time.time(),
                }
            )
            self._quotas[(res.day, res.scope)] = updated
            return updated

    def release_quota(self, reservation_id: str) -> bool:
        if self._db_path_provider is not None:
            def _op(conn: sqlite3.Connection) -> bool:
                res_row = conn.execute(
                    "SELECT day, scope, estimated_tokens FROM state_quota_reservations WHERE reservation_id = ?",
                    (reservation_id,),
                ).fetchone()
                if res_row is None:
                    return False
                conn.execute("DELETE FROM state_quota_reservations WHERE reservation_id = ?", (reservation_id,))
                conn.execute(
                    "UPDATE state_quota_records SET reserved_tokens = MAX(0, reserved_tokens - ?), updated_at = ? WHERE day = ? AND scope = ?",
                    (int(res_row["estimated_tokens"]), time.time(), str(res_row["day"]), str(res_row["scope"])),
                )
                return True
            return bool(self._run_db_tx(_op, write=True))

        with self._lock:
            res = self._reservations.pop(reservation_id, None)
            if res is None:
                return False
            self._reservations_by_key = {k: v for k, v in self._reservations_by_key.items() if v != reservation_id}
            q = self.get_quota(res.day, res.scope)
            self._quotas[(res.day, res.scope)] = q.model_copy(
                update={
                    "reserved_tokens": max(0, q.reserved_tokens - res.estimated_tokens),
                    "updated_at": time.time(),
                }
            )
            return True

    def expire_stale_quota_reservations(
        self,
        *,
        max_age_sec: float = 1800.0,
        now_ts: float | None = None,
    ) -> int:
        cutoff = (float(now_ts) if now_ts is not None else time.time()) - max(0.0, float(max_age_sec))
        if self._db_path_provider is not None:
            def _op(conn: sqlite3.Connection) -> int:
                rows = conn.execute(
                    "SELECT reservation_id, day, scope, estimated_tokens FROM state_quota_reservations WHERE created_at <= ?",
                    (cutoff,),
                ).fetchall()
                if not rows:
                    return 0
                now = time.time()
                for r in rows:
                    conn.execute("DELETE FROM state_quota_reservations WHERE reservation_id = ?", (str(r["reservation_id"]),))
                    conn.execute(
                        "UPDATE state_quota_records SET reserved_tokens = MAX(0, reserved_tokens - ?), updated_at = ? WHERE day = ? AND scope = ?",
                        (int(r["estimated_tokens"]), now, str(r["day"]), str(r["scope"])),
                    )
                return len(rows)
            return int(self._run_db_tx(_op, write=True))

        with self._lock:
            expired_ids = [rid for rid, r in self._reservations.items() if r.created_at <= cutoff]
            for rid in expired_ids:
                res = self._reservations.pop(rid)
                self._reservations_by_key = {k: v for k, v in self._reservations_by_key.items() if v != rid}
                q = self.get_quota(res.day, res.scope)
                self._quotas[(res.day, res.scope)] = q.model_copy(
                    update={"reserved_tokens": max(0, q.reserved_tokens - res.estimated_tokens), "updated_at": time.time()}
                )
            return len(expired_ids)

    # --- Concurrencia y checkpoints autoritativos ---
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
        """Registra de forma autoritativa un checkpoint inmutable rechazando generaciones obsoletas o trabajos cancelados."""
        with self._lock:
            self._assert_fencing_token(
                ref.job_id,
                ref.fencing_token,
                worker_id=worker_id,
                lease_id=lease_id,
                now_ts=now_ts,
            )
            cur_job = self.job_store.get_job(ref.job_id)
            if cur_job is not None and cur_job.state in (DurableJobState.CANCELLED, DurableJobState.COMPLETED):
                raise InvalidStateTransitionError(
                    f"No se puede registrar checkpoint para trabajo '{ref.job_id}' en estado terminal {cur_job.state.value}."
                )

            if self._db_path_provider is not None:
                def _op(conn: sqlite3.Connection) -> CheckpointReference:
                    row = conn.execute(
                        "SELECT block_id, job_id, work_id, block_index, object_key, fencing_token, params_fingerprint, proxy_sha256, sha256, committed_at "
                        "FROM checkpoint_references WHERE job_id = ? AND block_index = ?",
                        (ref.job_id, ref.block_index),
                    ).fetchone()
                    if row is not None:
                        existing_ft = int(row["fencing_token"])
                        if existing_ft > ref.fencing_token:
                            raise FencingTokenMismatchError(
                                f"Checkpoint de generación antigua rechazado: bloque {ref.block_index} "
                                f"(recibido={ref.fencing_token} < existente={existing_ft})."
                            )
                        if str(row["block_id"]) == ref.block_id and str(row["sha256"]) == ref.sha256:
                            return CheckpointReference(
                                block_id=str(row["block_id"]),
                                job_id=str(row["job_id"]),
                                work_id=str(row["work_id"]),
                                block_index=int(row["block_index"]),
                                object_key=str(row["object_key"]),
                                fencing_token=existing_ft,
                                params_fingerprint=str(row["params_fingerprint"]),
                                proxy_sha256=str(row["proxy_sha256"]),
                                sha256=str(row["sha256"]),
                                committed_at=float(row["committed_at"]),
                            )
                    conn.execute(
                        """
                        INSERT INTO checkpoint_references
                        (job_id, block_index, block_id, work_id, object_key, fencing_token, params_fingerprint, proxy_sha256, sha256, committed_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(job_id, block_index) DO UPDATE SET
                            block_id = excluded.block_id,
                            work_id = excluded.work_id,
                            object_key = excluded.object_key,
                            fencing_token = excluded.fencing_token,
                            params_fingerprint = excluded.params_fingerprint,
                            proxy_sha256 = excluded.proxy_sha256,
                            sha256 = excluded.sha256,
                            committed_at = excluded.committed_at
                        """,
                        (
                            ref.job_id,
                            ref.block_index,
                            ref.block_id,
                            ref.work_id,
                            ref.object_key,
                            ref.fencing_token,
                            ref.params_fingerprint,
                            ref.proxy_sha256,
                            ref.sha256,
                            ref.committed_at,
                        ),
                    )
                    return ref
                return self._run_db_tx(_op, write=True)

            job_cps = self._checkpoints.setdefault(ref.job_id, {})
            existing = job_cps.get(ref.block_index)
            if existing is not None:
                if existing.fencing_token > ref.fencing_token:
                    raise FencingTokenMismatchError(
                        f"Checkpoint de generación antigua rechazado: bloque {ref.block_index} "
                        f"(recibido={ref.fencing_token} < existente={existing.fencing_token})."
                    )
                if existing.block_id == ref.block_id and existing.sha256 == ref.sha256:
                    return existing
            job_cps[ref.block_index] = ref
            return ref

    def list_checkpoint_references(self, job_id: str) -> list[CheckpointReference]:
        if self._db_path_provider is not None:
            def _op(conn: sqlite3.Connection) -> list[CheckpointReference]:
                rows = conn.execute(
                    "SELECT block_id, job_id, work_id, block_index, object_key, fencing_token, params_fingerprint, proxy_sha256, sha256, committed_at "
                    "FROM checkpoint_references WHERE job_id = ? ORDER BY block_index ASC",
                    (job_id,),
                ).fetchall()
                return [
                    CheckpointReference(
                        block_id=str(r["block_id"]),
                        job_id=str(r["job_id"]),
                        work_id=str(r["work_id"]),
                        block_index=int(r["block_index"]),
                        object_key=str(r["object_key"]),
                        fencing_token=int(r["fencing_token"]),
                        params_fingerprint=str(r["params_fingerprint"]),
                        proxy_sha256=str(r["proxy_sha256"]),
                        sha256=str(r["sha256"]),
                        committed_at=float(r["committed_at"]),
                    )
                    for r in rows
                ]
            return self._run_db_tx(_op, write=False)
        with self._lock:
            job_cps = self._checkpoints.get(job_id, {})
            return [job_cps[idx] for idx in sorted(job_cps.keys())]
