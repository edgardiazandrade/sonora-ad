"""Capa de persistencia durable y adaptador local simulado de almacenamiento de objetos (Fase 3.2).

Separa estrictamente:
1. Metadatos y estados de trabajos (`jobs/{job_id}/state.json`)
2. Proxies temporales persistidos para recuperación (`jobs/{job_id}/proxy/{proxy_sha256}.mp4`)
3. Resultados parciales de Gemini (`jobs/{job_id}/blocks/{block_id}.json`)
4. Guiones y manifests definitivos (`manifests/{work_id}/manifest.json`)
5. Huellas acústicas (`fingerprints/{work_id}/{reference_id}.sraf`)
6. Caché de identificación homologada (`identifications/{cache_key}.json`)

En esta fase se utiliza exclusivamente un adaptador local simulado ubicado fuera de los
directorios temporales de trabajo para demostrar supervivencia a borrados temporales y reinicios
sin tocar Cloudflare R2 real.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from abc import ABC, abstractmethod
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field


class ObjectStorageError(RuntimeError):
    """Error base para operaciones de almacenamiento de objetos."""


class ObjectStorageNotFoundError(ObjectStorageError):
    """El objeto solicitado no existe en el almacenamiento."""


class ObjectStorageTransientError(ObjectStorageError):
    """Error temporal de red, timeout o indisponibilidad del almacenamiento."""


class ObjectStorageAuthError(ObjectStorageError):
    """Error permanente de credenciales o autenticación de acceso al almacenamiento."""


class ObjectStoragePermissionError(ObjectStorageAuthError):
    """Error permanente de permisos insuficientes (HTTP 403 / AccessDenied)."""


class ObjectStorageIntegrityError(ObjectStorageError):
    """Fallo de integridad (SHA-256, tamaño o payload JSON corrupto)."""


class ObjectStorageConfigurationError(ObjectStorageError):
    """Configuración faltante o inválida del adaptador de almacenamiento."""


class ObjectStorageUploadError(ObjectStorageError):
    """Error durante la carga simple o multipart de un objeto."""


# Alias explícitos de la jerarquía de errores (Fase 3.5D, sin duplicar clases)
StorageConfigurationError = ObjectStorageConfigurationError
StorageAuthenticationError = ObjectStorageAuthError
StoragePermissionError = ObjectStoragePermissionError
StorageNotFoundError = ObjectStorageNotFoundError
StorageTransientError = ObjectStorageTransientError
StorageIntegrityError = ObjectStorageIntegrityError
StorageUploadError = ObjectStorageUploadError


class CorruptStoredObjectError(ObjectStorageIntegrityError, ValueError):
    """Indica que un objeto almacenado existe pero su contenido JSON o integridad está corrupto."""


class IncompatibleSchemaVersionError(ValueError):
    """Indica que el objeto almacenado tiene una versión de esquema incompatible."""


class OptimisticLockError(RuntimeError):
    """Indica conflicto de versión al actualizar concurrentemente el estado de un trabajo."""


class RetentionPolicy(BaseModel):
    """Política diferenciada de retención por tipo de artefacto (Fase 3.5B)."""

    temp_proxy_ttl_sec: float = 86_400.0          # 24 h para trabajos terminales
    checkpoint_ttl_sec: float = 86_400.0 * 3.0    # 72 h para trabajos terminales
    manifest_ttl_sec: float | None = None         # Permanente (nunca expira por limpieza ordinaria)
    fingerprint_sraf_ttl_sec: float | None = None # Permanente (nunca expira por limpieza ordinaria)
    protect_recoverable: bool = True              # RECOVERABLE nunca se borra por limpieza ordinaria


SUPPORTED_JOB_SCHEMA_VERSION = 1

_PIPELINE_SECRET_RE = __import__("re").compile(
    r"(AIza[0-9A-Za-z\-_]{20,}|Bearer\s+[0-9A-Za-z\-_\.]+|(?:X-Amz-Signature|token|api_key)=[^&\s]+)",
    __import__("re").IGNORECASE,
)


def emit_pipeline_event(
    event_name: str,
    *,
    job_id: str | None = None,
    block_id: str | None = None,
    events_sink: list[dict[str, Any]] | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Emite un evento estructurado y sanitizado (nunca registra API keys, tokens ni media)."""
    rec: dict[str, Any] = {
        "ts": round(time.time(), 3),
        "event": event_name,
    }
    if job_id:
        rec["job_id"] = str(job_id)
    if block_id:
        rec["block_id"] = str(block_id)
    for k, v in fields.items():
        if v is None:
            continue
        if isinstance(v, str):
            rec[k] = _PIPELINE_SECRET_RE.sub("[REDACTED]", v)[:240]
        else:
            rec[k] = v
    if events_sink is not None:
        events_sink.append(rec)
    kv = " ".join(f"{k}={v}" for k, v in rec.items() if k not in ("ts", "event"))
    print(f"[PIPELINE:{event_name}] {kv}".strip())
    return rec


class ObjectMeta(BaseModel):
    key: str
    size_bytes: int
    sha256: str = ""
    etag: str = ""
    content_type: str = "application/octet-stream"
    updated_at: float = Field(default_factory=time.time)
    metadata: dict[str, str] = Field(default_factory=dict)

    @property
    def size(self) -> int:
        return self.size_bytes

    @property
    def last_modified(self) -> float:
        return self.updated_at


class ObjectStorageAdapter(ABC):
    """Interfaz abstracta de almacenamiento de objetos (compatible con futura implementación R2)."""

    @abstractmethod
    def put_bytes(
        self,
        key: str,
        data: bytes,
        content_type: str = "application/octet-stream",
        metadata: dict[str, str] | None = None,
    ) -> ObjectMeta:
        ...

    @abstractmethod
    def get_bytes(self, key: str) -> bytes | None:
        ...

    @abstractmethod
    def put_json(self, key: str, payload: dict[str, Any]) -> ObjectMeta:
        ...

    @abstractmethod
    def get_json(self, key: str) -> dict[str, Any] | None:
        ...

    @abstractmethod
    def exists(self, key: str) -> bool:
        ...

    def object_exists(self, key: str) -> bool:
        """Alias explícito de `exists()` para el contrato formal Fase 3.5B."""
        return self.exists(key)

    @abstractmethod
    def head_object(self, key: str) -> ObjectMeta | None:
        """Devuelve metadatos estructurados del objeto o None si no existe."""
        ...

    @abstractmethod
    def delete(self, key: str) -> bool:
        ...

    def delete_object(self, key: str) -> bool:
        """Alias explícito de `delete()` para el contrato formal Fase 3.5B."""
        return self.delete(key)

    @abstractmethod
    def list_keys(self, prefix: str = "") -> list[str]:
        ...

    def put_file_streaming(
        self,
        key: str,
        src_path: Path,
        content_type: str = "application/octet-stream",
        chunk_size: int = 1024 * 1024,
        metadata: dict[str, str] | None = None,
    ) -> ObjectMeta:
        """Persiste un archivo por bloques (fallback por defecto para adaptadores simples)."""
        return self.put_bytes(key, Path(src_path).read_bytes(), content_type=content_type, metadata=metadata)

    def put_file(
        self,
        key: str,
        src_path: Path,
        content_type: str = "application/octet-stream",
        chunk_size: int = 1024 * 1024,
        metadata: dict[str, str] | None = None,
    ) -> ObjectMeta:
        """Alias explícito de `put_file_streaming()` para el contrato formal Fase 3.5D."""
        return self.put_file_streaming(
            key,
            src_path,
            content_type=content_type,
            chunk_size=chunk_size,
            metadata=metadata,
        )

    def verify_object_sha256_streaming(
        self,
        key: str,
        expected_sha256: str,
        chunk_size: int = 1024 * 1024,
    ) -> bool:
        """Verifica SHA-256 sin exigir carga completa en RAM cuando el adaptador soporta streaming."""
        raw = self.get_bytes(key)
        if raw is None:
            return False
        return hashlib.sha256(raw).hexdigest() == expected_sha256

    def copy_to_file_streaming(
        self,
        key: str,
        dst_path: Path,
        chunk_size: int = 1024 * 1024,
    ) -> bool:
        """Materializa un objeto almacenado a un archivo local por bloques."""
        raw = self.get_bytes(key)
        if raw is None:
            return False
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        dst_path.write_bytes(raw)
        return True


class LocalSimulatedObjectStorage(ObjectStorageAdapter):
    """Adaptador local simulado de almacenamiento de objetos (escritura atómica .part + os.replace).

    Se almacena fuera de `work/server_jobs` para simular durabilidad independiente del directorio
    temporal de cada ejecución. Nunca contacta servicios externos ni R2 real.
    """

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self._io_lock = threading.RLock()

    def _resolve_key(self, key: str) -> Path:
        clean = key.strip().lstrip("/").replace("\\", "/")
        if not clean or ".." in clean.split("/"):
            raise ValueError(f"Clave de objeto inválida: {key!r}")
        with self._io_lock:
            target = (self.root_dir / clean).resolve(strict=False)
            if not target.is_relative_to(self.root_dir):
                raise ValueError(f"Ruta fuera del root de almacenamiento: {key!r}")
            return target

    @staticmethod
    def compute_sha256(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def _meta_sidecar(self, target: Path) -> Path:
        return target.with_name(f".{target.name}.meta.json")

    def _write_sidecar(self, target: Path, meta: ObjectMeta) -> None:
        sidecar = self._meta_sidecar(target)
        tmp = sidecar.with_name(f".{sidecar.name}.{threading.get_ident()}.part")
        try:
            tmp.write_text(json.dumps(meta.model_dump(mode="json"), ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, sidecar)
        except Exception:
            tmp.unlink(missing_ok=True)

    def put_bytes(
        self,
        key: str,
        data: bytes,
        content_type: str = "application/octet-stream",
        metadata: dict[str, str] | None = None,
    ) -> ObjectMeta:
        target = self._resolve_key(key)
        sha = self.compute_sha256(data)
        etag = hashlib.md5(data).hexdigest()
        now = time.time()
        meta = ObjectMeta(
            key=key,
            size_bytes=len(data),
            sha256=sha,
            etag=etag,
            content_type=content_type,
            updated_at=now,
            metadata=dict(metadata or {}),
        )
        with self._io_lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f".{target.name}.{threading.get_ident()}.part")
            try:
                tmp.write_bytes(data)
                os.replace(tmp, target)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
            self._write_sidecar(target, meta)
        return meta

    def put_file_streaming(
        self,
        key: str,
        src_path: Path,
        content_type: str = "application/octet-stream",
        chunk_size: int = 1024 * 1024,
        metadata: dict[str, str] | None = None,
    ) -> ObjectMeta:
        target = self._resolve_key(key)
        src = Path(src_path)
        hasher = hashlib.sha256()
        md5_hasher = hashlib.md5()
        total_bytes = 0
        with self._io_lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f".{target.name}.{threading.get_ident()}.part")
            try:
                with src.open("rb") as fin, tmp.open("wb") as fout:
                    while True:
                        buf = fin.read(chunk_size)
                        if not buf:
                            break
                        hasher.update(buf)
                        md5_hasher.update(buf)
                        fout.write(buf)
                        total_bytes += len(buf)
                os.replace(tmp, target)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
            meta = ObjectMeta(
                key=key,
                size_bytes=total_bytes,
                sha256=hasher.hexdigest(),
                etag=md5_hasher.hexdigest(),
                content_type=content_type,
                updated_at=time.time(),
                metadata=dict(metadata or {}),
            )
            self._write_sidecar(target, meta)
        return meta

    def verify_object_sha256_streaming(
        self,
        key: str,
        expected_sha256: str,
        chunk_size: int = 1024 * 1024,
    ) -> bool:
        target = self._resolve_key(key)
        with self._io_lock:
            if not target.is_file():
                return False
            hasher = hashlib.sha256()
            with target.open("rb") as fin:
                while True:
                    buf = fin.read(chunk_size)
                    if not buf:
                        break
                    hasher.update(buf)
            return hasher.hexdigest() == expected_sha256

    def copy_to_file_streaming(
        self,
        key: str,
        dst_path: Path,
        chunk_size: int = 1024 * 1024,
    ) -> bool:
        target = self._resolve_key(key)
        with self._io_lock:
            if not target.is_file():
                return False
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            with target.open("rb") as fin, dst_path.open("wb") as fout:
                while True:
                    buf = fin.read(chunk_size)
                    if not buf:
                        break
                    fout.write(buf)
            return True

    def get_bytes(self, key: str) -> bytes | None:
        target = self._resolve_key(key)
        with self._io_lock:
            if not target.is_file():
                return None
            return target.read_bytes()

    def put_json(self, key: str, payload: dict[str, Any]) -> ObjectMeta:
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return self.put_bytes(key, raw, content_type="application/json")

    def get_json(self, key: str) -> dict[str, Any] | None:
        raw = self.get_bytes(key)
        if raw is None:
            return None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise CorruptStoredObjectError(f"Objeto JSON corrupto en clave '{key}': {exc}") from exc
        if not isinstance(parsed, dict):
            raise CorruptStoredObjectError(f"Objeto JSON inválido en clave '{key}': se esperaba dict.")
        return parsed

    def exists(self, key: str) -> bool:
        target = self._resolve_key(key)
        with self._io_lock:
            return target.is_file()

    def head_object(self, key: str) -> ObjectMeta | None:
        target = self._resolve_key(key)
        with self._io_lock:
            if not target.is_file():
                return None
            stat = target.stat()
            sidecar = self._meta_sidecar(target)
            if sidecar.is_file():
                try:
                    raw_meta = json.loads(sidecar.read_text(encoding="utf-8"))
                    meta = ObjectMeta.model_validate(raw_meta)
                    if meta.size_bytes == stat.st_size:
                        return meta
                except Exception:
                    pass
            # Reconstruir metadatos en streaming si no hay sidecar o cambió el archivo
            sha_h = hashlib.sha256()
            md5_h = hashlib.md5()
            with target.open("rb") as fin:
                while True:
                    buf = fin.read(1024 * 1024)
                    if not buf:
                        break
                    sha_h.update(buf)
                    md5_h.update(buf)
            return ObjectMeta(
                key=key,
                size_bytes=stat.st_size,
                sha256=sha_h.hexdigest(),
                etag=md5_h.hexdigest(),
                content_type="application/json" if target.suffix == ".json" else "application/octet-stream",
                updated_at=stat.st_mtime,
                metadata={},
            )

    def delete(self, key: str) -> bool:
        target = self._resolve_key(key)
        with self._io_lock:
            if not target.is_file():
                return False
            target.unlink(missing_ok=True)
            self._meta_sidecar(target).unlink(missing_ok=True)
            return True

    def list_keys(self, prefix: str = "") -> list[str]:
        clean_prefix = prefix.strip().lstrip("/").replace("\\", "/")
        results: list[str] = []
        with self._io_lock:
            if not self.root_dir.exists():
                return []
            for p in self.root_dir.rglob("*"):
                if not p.is_file() or p.name.endswith(".part") or p.name.endswith(".meta.json"):
                    continue
                rel = p.relative_to(self.root_dir).as_posix()
                if not clean_prefix or rel.startswith(clean_prefix):
                    results.append(rel)
        results.sort()
        return results


class DurableJobState(str, Enum):
    CREATED = "CREATED"
    UPLOADING = "UPLOADING"
    UPLOADED = "UPLOADED"
    QUEUED = "QUEUED"
    PREPARING_MEDIA = "PREPARING_MEDIA"
    ANALYZING = "ANALYZING"
    BLOCK_COMPLETED = "BLOCK_COMPLETED"
    GENERATING_SCRIPT = "GENERATING_SCRIPT"
    GENERATING_MANIFEST = "GENERATING_MANIFEST"
    COMPLETED = "COMPLETED"
    RECOVERABLE = "RECOVERABLE"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


INTERRUPTED_ACTIVE_STATES: frozenset[DurableJobState] = frozenset(
    {
        DurableJobState.UPLOADING,
        DurableJobState.UPLOADED,
        DurableJobState.QUEUED,
        DurableJobState.PREPARING_MEDIA,
        DurableJobState.ANALYZING,
        DurableJobState.BLOCK_COMPLETED,
        DurableJobState.GENERATING_SCRIPT,
        DurableJobState.GENERATING_MANIFEST,
    }
)

NON_EXPIRABLE_STATES: frozenset[DurableJobState] = INTERRUPTED_ACTIVE_STATES | frozenset(
    {
        DurableJobState.RECOVERABLE,
    }
)

TERMINAL_PROTECTED_STATES: frozenset[DurableJobState] = frozenset(
    {
        DurableJobState.COMPLETED,
        DurableJobState.CANCELLED,
    }
)


class DurableJobRecord(BaseModel):
    job_id: str
    work_id: str
    owner_id: str
    source_kind: str = "local"
    mode: str = "both"
    original_filename: str = ""
    proxy_sha256: str = ""
    processing_params: dict[str, Any] = Field(default_factory=dict)
    planned_blocks: list[dict[str, Any]] = Field(default_factory=list)
    identification: dict[str, Any] | None = None
    state: DurableJobState = DurableJobState.CREATED
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)
    progress_percent: int = 0
    progress_message: str = ""
    total_blocks: int = 0
    completed_blocks: int = 0
    error_report: dict[str, Any] | None = None
    proxy_key: str | None = None
    manifest_key: str | None = None
    identification_key: str | None = None
    expires_at: float | None = None
    version: int = 1
    schema_version: int = SUPPORTED_JOB_SCHEMA_VERSION


class DurableJobStore:
    """Repositorio durable de metadatos de trabajos (fuente de verdad en ObjectStorageAdapter).

    `_cache` es únicamente una caché en memoria: toda transición se persiste atómicamente en el
    almacenamiento durable con bloqueo por `job_id` y control de versión optimista.
    """

    def __init__(self, storage: ObjectStorageAdapter) -> None:
        self.storage = storage
        self._global_lock = threading.RLock()
        self._job_locks: dict[str, threading.RLock] = {}
        self._cache: dict[str, DurableJobRecord] = {}

    def _job_lock(self, job_id: str) -> threading.RLock:
        with self._global_lock:
            lk = self._job_locks.get(job_id)
            if lk is None:
                lk = threading.RLock()
                self._job_locks[job_id] = lk
            return lk

    @staticmethod
    def job_state_key(job_id: str) -> str:
        return f"jobs/{job_id}/state.json"

    @staticmethod
    def proxy_object_key(job_id: str, proxy_sha256: str) -> str:
        return f"jobs/{job_id}/proxy/{proxy_sha256[:24]}.mp4"

    @staticmethod
    def manifest_object_key(work_id: str) -> str:
        safe = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in work_id).strip("_") or "work"
        return f"manifests/{safe}/manifest.json"

    @staticmethod
    def package_owner_key(work_id: str) -> str:
        safe = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in work_id).strip("_") or "work"
        return f"package_owners/{safe}.json"

    def save_package_owner(
        self,
        work_id: str,
        owner_id: str,
        *,
        source_type: str = "local",
        job_id: str = "",
    ) -> str:
        """Persiste de forma durable la propiedad de un paquete privado (sobrevive a pérdida de SQLite)."""
        key = self.package_owner_key(work_id)
        payload = {
            "work_id": work_id,
            "owner_id": owner_id,
            "source_type": source_type,
            "job_id": job_id,
            "updated_at": time.time(),
            "schema_version": SUPPORTED_JOB_SCHEMA_VERSION,
        }
        self.storage.put_json(key, payload)
        return key

    def get_package_owner(self, work_id: str) -> dict[str, Any] | None:
        """Recupera el registro durable de propiedad de un paquete (o busca respaldo en jobs por work_id)."""
        key = self.package_owner_key(work_id)
        try:
            raw = self.storage.get_json(key)
            if raw is not None and raw.get("owner_id"):
                return raw
        except CorruptStoredObjectError:
            pass
        for rec in self.list_jobs():
            if rec.work_id == work_id and rec.owner_id:
                return {
                    "work_id": rec.work_id,
                    "owner_id": rec.owner_id,
                    "source_type": rec.source_kind,
                    "job_id": rec.job_id,
                }
        return None

    @staticmethod
    def _extract_dedup_config(mode: str, processing_params: dict[str, Any] | None) -> tuple[str, bool, bool, float]:
        """Normaliza la configuración funcional relevante para deduplicación (incluye extended_ad).

        Registros antiguos sin `extended_ad`/`general`/`analysis_fps` resuelven de forma explícita
        y retrocompatible a `(mode, False, True, 1.0)`.
        """
        params = processing_params or {}
        return (
            str(mode or "both"),
            bool(params.get("extended_ad", False)),
            bool(params.get("general", True)),
            round(float(params.get("analysis_fps", 1.0)), 3),
        )

    def create_or_get_job(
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
        events_sink: list[dict[str, Any]] | None = None,
    ) -> tuple[DurableJobRecord, bool]:
        """Crea un trabajo nuevo o devuelve el existente de forma idempotente (sin duplicar)."""
        with self._job_lock(job_id):
            existing = self.get_job(job_id)
            if existing is not None:
                return existing, False

            # Deduplicación por (owner_id, proxy_sha256, configuración funcional completa) si hay un trabajo vigente
            if proxy_sha256:
                target_cfg = self._extract_dedup_config(mode, processing_params)
                for rec in self.list_jobs():
                    if (
                        rec.owner_id == owner_id
                        and rec.proxy_sha256 == proxy_sha256
                        and self._extract_dedup_config(rec.mode, rec.processing_params) == target_cfg
                        and rec.state not in (DurableJobState.FAILED, DurableJobState.CANCELLED)
                    ):
                        return rec, False

            now = time.time()
            rec = DurableJobRecord(
                job_id=job_id,
                work_id=work_id,
                owner_id=owner_id,
                source_kind=source_kind,
                mode=mode,
                original_filename=original_filename,
                proxy_sha256=proxy_sha256,
                processing_params=dict(processing_params or {}),
                state=DurableJobState.CREATED,
                created_at=now,
                updated_at=now,
                total_blocks=max(0, total_blocks),
                expires_at=(now + ttl_sec) if ttl_sec and ttl_sec > 0 else None,
                version=1,
            )
            self.storage.put_json(self.job_state_key(job_id), rec.model_dump(mode="json"))
            self._cache[job_id] = rec
            emit_pipeline_event(
                "JOB_CREATED",
                job_id=job_id,
                events_sink=events_sink,
                work_id=work_id,
                mode=mode,
                source_kind=source_kind,
            )
            return rec, True

    def get_job(self, job_id: str) -> DurableJobRecord | None:
        with self._job_lock(job_id):
            raw = self.storage.get_json(self.job_state_key(job_id))
            if raw is None:
                self._cache.pop(job_id, None)
                return None
            sv = raw.get("schema_version", SUPPORTED_JOB_SCHEMA_VERSION)
            if sv != SUPPORTED_JOB_SCHEMA_VERSION:
                raise IncompatibleSchemaVersionError(
                    f"Versión de esquema incompatible para trabajo '{job_id}': {sv} (esperada {SUPPORTED_JOB_SCHEMA_VERSION})."
                )
            rec = DurableJobRecord.model_validate(raw)
            self._cache[job_id] = rec
            return rec

    def list_jobs(self) -> list[DurableJobRecord]:
        keys = self.storage.list_keys("jobs/")
        out: list[DurableJobRecord] = []
        for k in keys:
            if not k.endswith("/state.json"):
                continue
            try:
                raw = self.storage.get_json(k)
                if raw is not None:
                    out.append(DurableJobRecord.model_validate(raw))
            except Exception:
                continue
        return out

    def transition_state(
        self,
        job_id: str,
        new_state: DurableJobState,
        *,
        expected_version: int | None = None,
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
        with self._job_lock(job_id):
            current = self.get_job(job_id)
            if current is None:
                raise KeyError(f"Trabajo '{job_id}' no encontrado en almacenamiento durable.")
            if expected_version is not None and current.version != expected_version:
                raise OptimisticLockError(
                    f"Conflicto de versión para {job_id}: esperada={expected_version}, actual={current.version}."
                )
            if current.state in TERMINAL_PROTECTED_STATES and new_state != current.state:
                raise OptimisticLockError(
                    f"Transición inválida para {job_id}: estado terminal {current.state.value} no puede cambiar a {new_state.value}."
                )
            updates: dict[str, Any] = {
                "state": new_state,
                "updated_at": time.time(),
                "version": current.version + 1,
            }
            if progress_percent is not None:
                updates["progress_percent"] = max(0, min(100, int(progress_percent)))
            if progress_message is not None:
                updates["progress_message"] = progress_message
            if total_blocks is not None:
                updates["total_blocks"] = max(0, int(total_blocks))
            if completed_blocks is not None:
                updates["completed_blocks"] = max(0, int(completed_blocks))
            if proxy_sha256 is not None:
                updates["proxy_sha256"] = proxy_sha256
            if proxy_key is not None:
                updates["proxy_key"] = proxy_key
            if manifest_key is not None:
                updates["manifest_key"] = manifest_key
            if identification_key is not None:
                updates["identification_key"] = identification_key
            if identification is not None:
                updates["identification"] = identification
            if planned_blocks is not None:
                updates["planned_blocks"] = planned_blocks
            if clear_error:
                updates["error_report"] = None
            elif error_report is not None:
                updates["error_report"] = error_report

            updated = current.model_copy(update=updates)
            self.storage.put_json(self.job_state_key(job_id), updated.model_dump(mode="json"))
            self._cache[job_id] = updated
            emit_pipeline_event(
                "JOB_STATE_PERSISTED",
                job_id=job_id,
                events_sink=events_sink,
                state=new_state.value,
                version=updated.version,
                progress=updated.progress_percent,
            )
            return updated

    def save_proxy(self, job_id: str, proxy_bytes: bytes) -> tuple[str, str]:
        """Persiste el proxy en almacenamiento durable, calcula SHA-256 y actualiza estado UPLOADED."""
        sha = LocalSimulatedObjectStorage.compute_sha256(proxy_bytes)
        key = self.proxy_object_key(job_id, sha)
        self.storage.put_bytes(key, proxy_bytes, content_type="video/mp4")
        if not self.storage.exists(key) or not self.storage.verify_object_sha256_streaming(key, sha):
            raise RuntimeError(f"Verificación fallida tras guardar proxy durable para {job_id}.")
        self.transition_state(
            job_id,
            DurableJobState.UPLOADED,
            proxy_sha256=sha,
            proxy_key=key,
            progress_percent=15,
            progress_message="Proxy persistido en almacenamiento durable.",
        )
        return key, sha

    def save_proxy_from_file(
        self,
        job_id: str,
        local_file: Path,
        *,
        expected_sha256: str | None = None,
        events_sink: list[dict[str, Any]] | None = None,
    ) -> tuple[str, str]:
        """Persiste el proxy por bloques desde disco (sin cargar todo el archivo en RAM) y verifica integridad."""
        src = Path(local_file)
        if not src.is_file():
            raise FileNotFoundError(f"Archivo proxy local inexistente: {src}")
        if expected_sha256:
            sha = expected_sha256
        else:
            hasher = hashlib.sha256()
            with src.open("rb") as fin:
                while True:
                    chunk = fin.read(1024 * 1024)
                    if not chunk:
                        break
                    hasher.update(chunk)
            sha = hasher.hexdigest()

        key = self.proxy_object_key(job_id, sha)
        meta = self.storage.put_file_streaming(key, src, content_type="video/mp4")
        if meta.sha256 != sha:
            self.storage.delete(key)
            raise RuntimeError(
                f"SHA-256 inconsistente durante persistencia streaming del proxy para {job_id}."
            )
        if not self.storage.exists(key) or not self.storage.verify_object_sha256_streaming(key, sha):
            self.storage.delete(key)
            raise RuntimeError(f"Verificación posterior a escritura fallida para el proxy de {job_id}.")
        self.transition_state(
            job_id,
            DurableJobState.UPLOADED,
            proxy_sha256=sha,
            proxy_key=key,
            progress_percent=15,
            progress_message="Proxy persistido y verificado en almacenamiento durable.",
            events_sink=events_sink,
        )
        return key, sha

    def verify_stored_proxy(self, job: DurableJobRecord) -> bool:
        if not job.proxy_key or not job.proxy_sha256:
            return False
        if not self.storage.exists(job.proxy_key):
            return False
        return self.storage.verify_object_sha256_streaming(job.proxy_key, job.proxy_sha256)

    def recover_interrupted_jobs_on_startup(self) -> list[DurableJobRecord]:
        """Escanea trabajos durables tras un reinicio y marca los interrumpidos como RECOVERABLE."""
        recovered: list[DurableJobRecord] = []
        for rec in self.list_jobs():
            if rec.state in INTERRUPTED_ACTIVE_STATES:
                updated = self.transition_state(
                    rec.job_id,
                    DurableJobState.RECOVERABLE,
                    progress_message="Trabajo recuperable tras reinicio del servidor.",
                )
                recovered.append(updated)
            elif rec.state == DurableJobState.RECOVERABLE:
                recovered.append(rec)
        return recovered

    def cleanup_expired_jobs(self, now_ts: float | None = None) -> list[str]:
        """Elimina artefactos temporales de trabajos terminales expirados sin borrar manifests ni trabajos recuperables."""
        now = now_ts if now_ts is not None else time.time()
        cleaned: list[str] = []
        for rec in self.list_jobs():
            if rec.expires_at is None or rec.expires_at > now:
                continue
            if rec.state in NON_EXPIRABLE_STATES:
                continue
            # Borrar proxy y bloques temporales solo de estados terminales expirados; conservar manifest definitivo
            for key in self.storage.list_keys(f"jobs/{rec.job_id}/"):
                self.storage.delete(key)
            self._cache.pop(rec.job_id, None)
            cleaned.append(rec.job_id)
        return cleaned
