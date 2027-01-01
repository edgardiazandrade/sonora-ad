"""Contratos de coordinación de leases y fencing tokens monotónicos (Fase 3.5B).

Separa explícitamente:
- Adquisición nueva (`acquire`) vs renovación (`renew`).
- Identidad completa del lease: `(job_id, worker_id, lease_id, fencing_token)`.
- Protección contra workers zombis mediante `fencing_token` estrictamente creciente por `job_id`.

ADVERTENCIA ARQUITECTÓNICA:
`LocalLeaseCoordinator` opera exclusivamente en memoria de un solo proceso.
NO provee exclusión distribuida entre múltiples procesos o instancias de Render.
En fases posteriores (3.5F), `PostgresLeaseCoordinator` implementará este mismo contrato
con transacciones SQL condicionales.
"""

from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Callable

from pydantic import BaseModel

FencingToken = int


class LeaseError(RuntimeError):
    """Error base para operaciones de leases y fencing tokens."""


class LeaseExpiredError(LeaseError):
    """Indica que el lease ya expiró y no puede renovarse ni autorizar escrituras."""


class LeaseLostError(LeaseError):
    """Indica que el worker perdió la propiedad del lease y debe detenerse sin confirmar resultados."""


class FencingTokenMismatchError(LeaseError):
    """Indica intento de operar con un fencing_token obsoleto o inválido."""


class Lease(BaseModel):
    job_id: str
    worker_id: str
    lease_id: str
    fencing_token: FencingToken
    acquired_at: float
    heartbeat_at: float
    expires_at: float


class LeaseAcquisitionResult(BaseModel):
    acquired: bool
    lease: Lease | None = None
    rejection_reason: str | None = None


class LeaseCoordinator(ABC):
    """Contrato desacoplado para coordinar la propiedad exclusiva de un trabajo."""

    @abstractmethod
    def acquire(
        self,
        job_id: str,
        worker_id: str,
        *,
        ttl_sec: float | None = None,
        now_ts: float | None = None,
    ) -> LeaseAcquisitionResult:
        """Intenta adquirir un lease nuevo (genera `lease_id` único e incrementa `fencing_token`).

        Reglas obligatorias:
        - Rechaza si existe un lease vigente no expirado (incluso del mismo `worker_id`; usar `renew()`).
        - Si el lease previo expiró o fue liberado, concede un nuevo `lease_id` con `fencing_token + 1`.
        """
        ...

    @abstractmethod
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
        """Renueva un lease vigente exigiendo coincidencia exacta de identidad y no expiración."""
        ...

    @abstractmethod
    def release(
        self,
        job_id: str,
        worker_id: str,
        lease_id: str,
        fencing_token: FencingToken,
    ) -> bool:
        """Libera un lease únicamente si coincide la identidad completa `(job_id, worker_id, lease_id, fencing_token)`."""
        ...

    @abstractmethod
    def validate(
        self,
        job_id: str,
        worker_id: str,
        lease_id: str,
        fencing_token: FencingToken,
        *,
        now_ts: float | None = None,
    ) -> bool:
        """Verifica que el lease sigue activo, no vencido y con el `fencing_token` vigente."""
        ...

    @abstractmethod
    def is_owner(
        self,
        job_id: str,
        worker_id: str,
        *,
        lease_id: str | None = None,
        fencing_token: FencingToken | None = None,
        now_ts: float | None = None,
    ) -> bool:
        """Indica si `worker_id` (y opcionalmente `lease_id`/`fencing_token`) posee el lease activo."""
        ...

    @abstractmethod
    def get_active_lease(self, job_id: str, *, now_ts: float | None = None) -> Lease | None:
        """Devuelve el lease activo no vencido para `job_id`, o None."""
        ...

    @abstractmethod
    def current_fencing_token(self, job_id: str) -> FencingToken:
        """Devuelve el último `fencing_token` emitido para `job_id` (0 si nunca tuvo lease)."""
        ...


class LocalLeaseCoordinator(LeaseCoordinator):
    """Implementación local thread-safe (un solo proceso) con referencia temporal monotónica.

    NO garantiza exclusión entre procesos ni entre instancias de Render.
    """

    DEFAULT_TTL_SEC: float = 120.0

    def __init__(self, *, default_ttl_sec: float = DEFAULT_TTL_SEC) -> None:
        self.default_ttl_sec = max(0.01, float(default_ttl_sec))
        self._lock = threading.RLock()
        self._leases: dict[str, Lease] = {}
        self._fencing_counters: dict[str, FencingToken] = {}

    @staticmethod
    def _now(now_ts: float | None) -> float:
        return float(now_ts) if now_ts is not None else time.monotonic()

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
        now = self._now(now_ts)
        ttl = max(0.01, float(ttl_sec)) if ttl_sec is not None else self.default_ttl_sec
        with self._lock:
            existing = self._leases.get(job_id)
            if existing is not None and now < existing.expires_at:
                reason = "lease_already_active_same_worker" if existing.worker_id == worker_id else "lease_held_by_other_worker"
                return LeaseAcquisitionResult(acquired=False, lease=None, rejection_reason=reason)

            next_token = self._fencing_counters.get(job_id, 0) + 1
            self._fencing_counters[job_id] = next_token
            lease = Lease(
                job_id=job_id,
                worker_id=worker_id,
                lease_id=uuid.uuid4().hex,
                fencing_token=next_token,
                acquired_at=now,
                heartbeat_at=now,
                expires_at=now + ttl,
            )
            self._leases[job_id] = lease
            return LeaseAcquisitionResult(acquired=True, lease=lease, rejection_reason=None)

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
        now = self._now(now_ts)
        ttl = max(0.01, float(ttl_sec)) if ttl_sec is not None else self.default_ttl_sec
        with self._lock:
            existing = self._leases.get(job_id)
            if existing is None:
                return LeaseAcquisitionResult(acquired=False, rejection_reason="lease_not_found")
            if now >= existing.expires_at:
                return LeaseAcquisitionResult(acquired=False, rejection_reason="lease_expired")
            if existing.worker_id != worker_id:
                return LeaseAcquisitionResult(acquired=False, rejection_reason="worker_id_mismatch")
            if existing.lease_id != lease_id:
                return LeaseAcquisitionResult(acquired=False, rejection_reason="lease_id_mismatch")
            if existing.fencing_token != fencing_token:
                return LeaseAcquisitionResult(acquired=False, rejection_reason="fencing_token_mismatch")

            renewed = existing.model_copy(
                update={
                    "heartbeat_at": now,
                    "expires_at": now + ttl,
                }
            )
            self._leases[job_id] = renewed
            return LeaseAcquisitionResult(acquired=True, lease=renewed, rejection_reason=None)

    def release(
        self,
        job_id: str,
        worker_id: str,
        lease_id: str,
        fencing_token: FencingToken,
    ) -> bool:
        with self._lock:
            existing = self._leases.get(job_id)
            if existing is None:
                return False
            if (
                existing.worker_id != worker_id
                or existing.lease_id != lease_id
                or existing.fencing_token != fencing_token
            ):
                return False
            self._leases.pop(job_id, None)
            return True

    def validate(
        self,
        job_id: str,
        worker_id: str,
        lease_id: str,
        fencing_token: FencingToken,
        *,
        now_ts: float | None = None,
    ) -> bool:
        now = self._now(now_ts)
        with self._lock:
            existing = self._leases.get(job_id)
            if existing is None or now >= existing.expires_at:
                return False
            current_ft = self._fencing_counters.get(job_id, 0)
            return (
                existing.worker_id == worker_id
                and existing.lease_id == lease_id
                and existing.fencing_token == fencing_token
                and fencing_token == current_ft
            )

    def is_owner(
        self,
        job_id: str,
        worker_id: str,
        *,
        lease_id: str | None = None,
        fencing_token: FencingToken | None = None,
        now_ts: float | None = None,
    ) -> bool:
        now = self._now(now_ts)
        with self._lock:
            existing = self._leases.get(job_id)
            if existing is None or now >= existing.expires_at:
                return False
            if existing.worker_id != worker_id:
                return False
            if lease_id is not None and existing.lease_id != lease_id:
                return False
            if fencing_token is not None and existing.fencing_token != fencing_token:
                return False
            return True

    def get_active_lease(self, job_id: str, *, now_ts: float | None = None) -> Lease | None:
        now = self._now(now_ts)
        with self._lock:
            existing = self._leases.get(job_id)
            if existing is None or now >= existing.expires_at:
                return None
            return existing

    def current_fencing_token(self, job_id: str) -> FencingToken:
        with self._lock:
            return self._fencing_counters.get(job_id, 0)


class SqliteLeaseCoordinator(LeaseCoordinator):
    """Coordinador de leases respaldado por SQLite WAL compartido en disco (Fase 3.5C).

    Permite coordinación real y atómica (`BEGIN IMMEDIATE`) entre múltiples procesos
    independientes del sistema operativo en la misma máquina.

    LIMITACIÓN EXPLÍCITA:
    SQLite local en disco NO sustituye a PostgreSQL ni demuestra exclusión distribuida
    entre instancias independientes de Render. En Fase 3.5F se implementará
    `PostgresLeaseCoordinator` con este mismo contrato.
    """

    DEFAULT_TTL_SEC: float = 120.0

    def __init__(
        self,
        db_path: Path | str | Callable[[], Path],
        *,
        default_ttl_sec: float = DEFAULT_TTL_SEC,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._db_path_source = db_path
        self.default_ttl_sec = max(0.01, float(default_ttl_sec))
        self._clock = clock
        self._init_lock = threading.RLock()
        self._initialized_paths: set[str] = set()

    def _resolve_db_path(self) -> Path:
        raw = self._db_path_source() if callable(self._db_path_source) else self._db_path_source
        return Path(raw)

    def _now(self, now_ts: float | None) -> float:
        if now_ts is not None:
            return float(now_ts)
        if self._clock is not None:
            return float(self._clock())
        return time.time()

    def _connect(self) -> sqlite3.Connection:
        db_path = self._resolve_db_path()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), timeout=20.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000;")
        key = str(db_path.resolve())
        with self._init_lock:
            if key not in self._initialized_paths:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS job_fencing_counters (
                        job_id TEXT PRIMARY KEY,
                        fencing_token INTEGER NOT NULL DEFAULT 0
                    );

                    CREATE TABLE IF NOT EXISTS job_leases (
                        job_id TEXT PRIMARY KEY,
                        worker_id TEXT NOT NULL,
                        lease_id TEXT NOT NULL,
                        fencing_token INTEGER NOT NULL,
                        acquired_at REAL NOT NULL,
                        heartbeat_at REAL NOT NULL,
                        expires_at REAL NOT NULL
                    );
                    """
                )
                self._initialized_paths.add(key)
        return conn

    def _run_tx(self, fn: Callable[[sqlite3.Connection], object], *, write: bool = True):
        last_exc: Exception | None = None
        for attempt in range(12):
            conn: sqlite3.Connection | None = None
            try:
                conn = self._connect()
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                result = fn(conn)
                if write:
                    conn.execute("COMMIT")
                return result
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
                raise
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
        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _row_to_lease(row: sqlite3.Row) -> Lease:
        return Lease(
            job_id=str(row["job_id"]),
            worker_id=str(row["worker_id"]),
            lease_id=str(row["lease_id"]),
            fencing_token=int(row["fencing_token"]),
            acquired_at=float(row["acquired_at"]),
            heartbeat_at=float(row["heartbeat_at"]),
            expires_at=float(row["expires_at"]),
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
        now = self._now(now_ts)
        ttl = max(0.01, float(ttl_sec)) if ttl_sec is not None else self.default_ttl_sec

        def _op(conn: sqlite3.Connection) -> LeaseAcquisitionResult:
            row = conn.execute(
                "SELECT job_id, worker_id, lease_id, fencing_token, acquired_at, heartbeat_at, expires_at "
                "FROM job_leases WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is not None and now < float(row["expires_at"]):
                reason = (
                    "lease_already_active_same_worker"
                    if str(row["worker_id"]) == worker_id
                    else "lease_held_by_other_worker"
                )
                return LeaseAcquisitionResult(acquired=False, lease=None, rejection_reason=reason)

            ctr = conn.execute(
                "SELECT fencing_token FROM job_fencing_counters WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            next_token = (int(ctr["fencing_token"]) if ctr is not None else 0) + 1
            conn.execute(
                """
                INSERT INTO job_fencing_counters (job_id, fencing_token)
                VALUES (?, ?)
                ON CONFLICT(job_id) DO UPDATE SET fencing_token = excluded.fencing_token
                """,
                (job_id, next_token),
            )
            lease_id = uuid.uuid4().hex
            expires_at = now + ttl
            conn.execute(
                """
                INSERT INTO job_leases (job_id, worker_id, lease_id, fencing_token, acquired_at, heartbeat_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    worker_id = excluded.worker_id,
                    lease_id = excluded.lease_id,
                    fencing_token = excluded.fencing_token,
                    acquired_at = excluded.acquired_at,
                    heartbeat_at = excluded.heartbeat_at,
                    expires_at = excluded.expires_at
                """,
                (job_id, worker_id, lease_id, next_token, now, now, expires_at),
            )
            lease = Lease(
                job_id=job_id,
                worker_id=worker_id,
                lease_id=lease_id,
                fencing_token=next_token,
                acquired_at=now,
                heartbeat_at=now,
                expires_at=expires_at,
            )
            return LeaseAcquisitionResult(acquired=True, lease=lease, rejection_reason=None)

        return self._run_tx(_op, write=True)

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
        now = self._now(now_ts)
        ttl = max(0.01, float(ttl_sec)) if ttl_sec is not None else self.default_ttl_sec

        def _op(conn: sqlite3.Connection) -> LeaseAcquisitionResult:
            row = conn.execute(
                "SELECT job_id, worker_id, lease_id, fencing_token, acquired_at, heartbeat_at, expires_at "
                "FROM job_leases WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                return LeaseAcquisitionResult(acquired=False, rejection_reason="lease_not_found")
            if now >= float(row["expires_at"]):
                return LeaseAcquisitionResult(acquired=False, rejection_reason="lease_expired")
            if str(row["worker_id"]) != worker_id:
                return LeaseAcquisitionResult(acquired=False, rejection_reason="worker_id_mismatch")
            if str(row["lease_id"]) != lease_id:
                return LeaseAcquisitionResult(acquired=False, rejection_reason="lease_id_mismatch")
            if int(row["fencing_token"]) != fencing_token:
                return LeaseAcquisitionResult(acquired=False, rejection_reason="fencing_token_mismatch")

            new_expires = now + ttl
            conn.execute(
                "UPDATE job_leases SET heartbeat_at = ?, expires_at = ? WHERE job_id = ? AND lease_id = ? AND fencing_token = ?",
                (now, new_expires, job_id, lease_id, fencing_token),
            )
            renewed = Lease(
                job_id=job_id,
                worker_id=worker_id,
                lease_id=lease_id,
                fencing_token=fencing_token,
                acquired_at=float(row["acquired_at"]),
                heartbeat_at=now,
                expires_at=new_expires,
            )
            return LeaseAcquisitionResult(acquired=True, lease=renewed, rejection_reason=None)

        return self._run_tx(_op, write=True)

    def release(
        self,
        job_id: str,
        worker_id: str,
        lease_id: str,
        fencing_token: FencingToken,
    ) -> bool:
        def _op(conn: sqlite3.Connection) -> bool:
            cur = conn.execute(
                "DELETE FROM job_leases WHERE job_id = ? AND worker_id = ? AND lease_id = ? AND fencing_token = ?",
                (job_id, worker_id, lease_id, fencing_token),
            )
            return cur.rowcount > 0

        return bool(self._run_tx(_op, write=True))

    def validate(
        self,
        job_id: str,
        worker_id: str,
        lease_id: str,
        fencing_token: FencingToken,
        *,
        now_ts: float | None = None,
    ) -> bool:
        now = self._now(now_ts)

        def _op(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT worker_id, lease_id, fencing_token, expires_at FROM job_leases WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None or now >= float(row["expires_at"]):
                return False
            ctr = conn.execute(
                "SELECT fencing_token FROM job_fencing_counters WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            current_ft = int(ctr["fencing_token"]) if ctr is not None else 0
            return (
                str(row["worker_id"]) == worker_id
                and str(row["lease_id"]) == lease_id
                and int(row["fencing_token"]) == fencing_token
                and fencing_token == current_ft
            )

        return bool(self._run_tx(_op, write=False))

    def is_owner(
        self,
        job_id: str,
        worker_id: str,
        *,
        lease_id: str | None = None,
        fencing_token: FencingToken | None = None,
        now_ts: float | None = None,
    ) -> bool:
        now = self._now(now_ts)

        def _op(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT worker_id, lease_id, fencing_token, expires_at FROM job_leases WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None or now >= float(row["expires_at"]):
                return False
            if str(row["worker_id"]) != worker_id:
                return False
            if lease_id is not None and str(row["lease_id"]) != lease_id:
                return False
            if fencing_token is not None and int(row["fencing_token"]) != fencing_token:
                return False
            return True

        return bool(self._run_tx(_op, write=False))

    def get_active_lease(self, job_id: str, *, now_ts: float | None = None) -> Lease | None:
        now = self._now(now_ts)

        def _op(conn: sqlite3.Connection) -> Lease | None:
            row = conn.execute(
                "SELECT job_id, worker_id, lease_id, fencing_token, acquired_at, heartbeat_at, expires_at "
                "FROM job_leases WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None or now >= float(row["expires_at"]):
                return None
            return self._row_to_lease(row)

        return self._run_tx(_op, write=False)

    def current_fencing_token(self, job_id: str) -> FencingToken:
        def _op(conn: sqlite3.Connection) -> int:
            ctr = conn.execute(
                "SELECT fencing_token FROM job_fencing_counters WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return int(ctr["fencing_token"]) if ctr is not None else 0

        return int(self._run_tx(_op, write=False))


class LeaseHeartbeat:
    """Mecanismo configurable de heartbeat local para mantener vivo un lease durante el procesamiento.

    Parámetros predeterminados (Fase 3.5C):
    - TTL: 120 segundos.
    - Heartbeat: 30 segundos.
    Admite reloj inyectable (`clock`) y renovación manual (`beat()`) para pruebas deterministas.
    """

    DEFAULT_TTL_SEC: float = 120.0
    DEFAULT_INTERVAL_SEC: float = 30.0

    def __init__(
        self,
        coordinator: LeaseCoordinator,
        lease: Lease,
        *,
        ttl_sec: float = DEFAULT_TTL_SEC,
        interval_sec: float = DEFAULT_INTERVAL_SEC,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.coordinator = coordinator
        self.lease = lease
        self.ttl_sec = max(0.05, float(ttl_sec))
        self.interval_sec = max(0.01, float(interval_sec))
        self._clock = clock
        self._stop_event = threading.Event()
        self._lost_event = threading.Event()
        self._lost_reason: str | None = None
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None

    @property
    def is_lost(self) -> bool:
        return self._lost_event.is_set()

    @property
    def lost_reason(self) -> str | None:
        with self._lock:
            return self._lost_reason

    def _now(self, now_ts: float | None = None) -> float | None:
        if now_ts is not None:
            return float(now_ts)
        if self._clock is not None:
            return float(self._clock())
        return None

    def beat(self, *, now_ts: float | None = None) -> bool:
        """Ejecuta un pulso de renovación. Marca pérdida de lease si es rechazado."""
        res = self.coordinator.renew(
            self.lease.job_id,
            self.lease.worker_id,
            self.lease.lease_id,
            self.lease.fencing_token,
            ttl_sec=self.ttl_sec,
            now_ts=self._now(now_ts),
        )
        with self._lock:
            if res.acquired and res.lease is not None:
                self.lease = res.lease
                return True
            self._lost_reason = res.rejection_reason or "lease_lost"
            self._lost_event.set()
            return False

    def ensure_valid(self, *, now_ts: float | None = None) -> None:
        """Valida que el lease sigue vigente y con fencing_token autoritativo; lanza error tipado si no."""
        if self._lost_event.is_set():
            reason = self.lost_reason or "lease_lost"
            if reason == "lease_expired":
                raise LeaseExpiredError(f"Lease expirado para trabajo '{self.lease.job_id}'.")
            if reason == "fencing_token_mismatch":
                raise FencingTokenMismatchError(
                    f"Fencing token obsoleto ({self.lease.fencing_token}) para trabajo '{self.lease.job_id}'."
                )
            raise LeaseLostError(
                f"Worker '{self.lease.worker_id}' perdió el lease de '{self.lease.job_id}' ({reason})."
            )

        ok = self.coordinator.validate(
            self.lease.job_id,
            self.lease.worker_id,
            self.lease.lease_id,
            self.lease.fencing_token,
            now_ts=self._now(now_ts),
        )
        if not ok:
            current_ft = self.coordinator.current_fencing_token(self.lease.job_id)
            with self._lock:
                self._lost_event.set()
                if current_ft != self.lease.fencing_token:
                    self._lost_reason = "fencing_token_mismatch"
                else:
                    self._lost_reason = "lease_expired"
            if current_ft != self.lease.fencing_token:
                raise FencingTokenMismatchError(
                    f"Fencing token obsoleto ({self.lease.fencing_token} != {current_ft}) "
                    f"para trabajo '{self.lease.job_id}'."
                )
            raise LeaseExpiredError(
                f"Lease '{self.lease.lease_id}' de '{self.lease.job_id}' expirado o liberado."
            )

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            while not self._stop_event.wait(self.interval_sec):
                if self._stop_event.is_set():
                    break
                if not self.beat():
                    break

        self._thread = threading.Thread(
            target=_loop,
            name=f"lease-hb-{self.lease.job_id[:12]}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, *, release: bool = True) -> bool:
        """Detiene el hilo de heartbeat y libera el lease SOLO si seguimos siendo propietarios exactos."""
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        if release:
            return self.coordinator.release(
                self.lease.job_id,
                self.lease.worker_id,
                self.lease.lease_id,
                self.lease.fencing_token,
            )
        return False
