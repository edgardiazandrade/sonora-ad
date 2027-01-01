"""Adaptador Cloudflare R2 compatible con `ObjectStorageAdapter` (Fase 3.5D).

Características principales:
- Configuración explícita mediante variables `SONORA_R2_*` (sin fallback silencioso).
- Ningún secreto se imprime, serializa ni aparece en excepciones o logs.
- Streaming y carga multipart con memoria acotada, reintentos limitados con backoff + jitter,
  `AbortMultipartUpload` ante fallos y verificación posterior contra SHA-256 real.
- ETag nunca se confunde con SHA-256.
- Paginación completa en `list_keys`, exclusión de sidecars `.meta.json` y protección de prefijo.
- Protección contra sobrescritura accidental de checkpoints inmutables por generación (`_g{N}.json`).
- R2 NO es fuente de verdad de leases ni de validez autoritativa de checkpoints: esa
  responsabilidad permanece en `StateRepository` y `LeaseCoordinator`.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import random
import re
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from src.durable_storage import (
    CorruptStoredObjectError,
    LocalSimulatedObjectStorage,
    ObjectMeta,
    ObjectStorageAdapter,
    StorageAuthenticationError,
    StorageConfigurationError,
    StorageIntegrityError,
    StorageNotFoundError,
    StoragePermissionError,
    StorageTransientError,
    StorageUploadError,
)

MIN_R2_MULTIPART_PART_BYTES = 8 * 1024 * 1024  # 8 MiB mínimo recomendado para Cloudflare R2
DEFAULT_MULTIPART_THRESHOLD_BYTES = 16 * 1024 * 1024  # 16 MiB
DEFAULT_MULTIPART_PART_BYTES = 8 * 1024 * 1024  # 8 MiB
_IMMUTABLE_CHECKPOINT_RE = re.compile(r"^jobs/[^/]+/blocks/[^/]+_g[1-9]\d*\.json$")
_SECRET_REDACT_RE = re.compile(
    r"(Authorization\s*:\s*[^\s,;]+|X-Amz-Signature=[^&\s]+|AWS4-HMAC-SHA256[^\n]*|AKIA[0-9A-Z]{16})",
    re.IGNORECASE,
)


def _sanitize_r2_message(msg: str, secrets_to_mask: tuple[str, ...] = ()) -> str:
    out = _SECRET_REDACT_RE.sub("[REDACTED]", str(msg or ""))
    for sec in secrets_to_mask:
        if sec and len(sec) >= 4:
            out = out.replace(sec, "[REDACTED]")
    return out[:300]


def _validate_r2_endpoint(endpoint_url: str, account_id: str) -> str:
    ep = (endpoint_url or "").strip().rstrip("/")
    acc = (account_id or "").strip()
    if not ep:
        if not acc:
            raise StorageConfigurationError(
                "Falta SONORA_R2_ENDPOINT_URL o SONORA_R2_ACCOUNT_ID para construir el endpoint de Cloudflare R2."
            )
        if not re.fullmatch(r"[a-zA-Z0-9_-]{8,64}", acc):
            raise StorageConfigurationError("SONORA_R2_ACCOUNT_ID tiene un formato inválido.")
        ep = f"https://{acc}.r2.cloudflarestorage.com"
    parsed = urlparse(ep)
    if parsed.scheme != "https" or not parsed.netloc:
        raise StorageConfigurationError(
            "SONORA_R2_ENDPOINT_URL debe ser una URL HTTPS válida (ej. https://<account_id>.r2.cloudflarestorage.com)."
        )
    if parsed.username or parsed.password:
        raise StorageConfigurationError("SONORA_R2_ENDPOINT_URL no debe incluir credenciales embebidas.")
    return ep


class R2Config(BaseModel):
    """Configuración explícita de Cloudflare R2 (nunca expone secretos en repr/logs)."""

    account_id: str = ""
    access_key_id: str
    secret_access_key: str
    bucket: str
    endpoint_url: str = ""
    region: str = "auto"
    key_prefix: str = ""
    multipart_threshold_bytes: int = DEFAULT_MULTIPART_THRESHOLD_BYTES
    multipart_part_size_bytes: int = DEFAULT_MULTIPART_PART_BYTES
    max_retries: int = 3
    base_backoff_sec: float = 0.25
    max_backoff_sec: float = 5.0
    connect_timeout_sec: float = 10.0
    read_timeout_sec: float = 60.0
    verify_after_multipart: bool = True
    protect_immutable_checkpoints: bool = True
    allow_small_parts_for_test: bool = False

    def validated(self) -> "R2Config":
        bucket = (self.bucket or "").strip()
        access_key = (self.access_key_id or "").strip()
        secret_key = (self.secret_access_key or "").strip()
        region = (self.region or "auto").strip() or "auto"
        missing: list[str] = []
        if not access_key:
            missing.append("SONORA_R2_ACCESS_KEY_ID")
        if not secret_key:
            missing.append("SONORA_R2_SECRET_ACCESS_KEY")
        if not bucket:
            missing.append("SONORA_R2_BUCKET")
        if not (self.endpoint_url or "").strip() and not (self.account_id or "").strip():
            missing.append("SONORA_R2_ACCOUNT_ID/SONORA_R2_ENDPOINT_URL")
        if missing:
            raise StorageConfigurationError(
                f"Configuración R2 incompleta; faltan variables obligatorias: {', '.join(missing)}."
            )
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket):
            raise StorageConfigurationError(f"Nombre de bucket R2 inválido: '{bucket}'.")
        endpoint = _validate_r2_endpoint(self.endpoint_url, self.account_id)
        min_part = 1024 if self.allow_small_parts_for_test else MIN_R2_MULTIPART_PART_BYTES
        if self.multipart_part_size_bytes < min_part:
            raise StorageConfigurationError(
                f"multipart_part_size_bytes ({self.multipart_part_size_bytes}) debe ser >= {min_part} bytes."
            )
        clean_prefix = (self.key_prefix or "").strip().strip("/").replace("\\", "/")
        if ".." in clean_prefix.split("/"):
            raise StorageConfigurationError("key_prefix inválido (no se permite '..').")
        return self.model_copy(
            update={
                "bucket": bucket,
                "access_key_id": access_key,
                "secret_access_key": secret_key,
                "endpoint_url": endpoint,
                "region": region,
                "key_prefix": clean_prefix,
                "max_retries": max(0, min(10, int(self.max_retries))),
            }
        )

    @classmethod
    def from_env(
        cls,
        env: dict[str, str] | None = None,
        *,
        key_prefix: str = "",
    ) -> "R2Config":
        src = env if env is not None else os.environ
        raw_cfg = cls(
            account_id=(src.get("SONORA_R2_ACCOUNT_ID") or "").strip(),
            access_key_id=(src.get("SONORA_R2_ACCESS_KEY_ID") or "").strip(),
            secret_access_key=(src.get("SONORA_R2_SECRET_ACCESS_KEY") or "").strip(),
            bucket=(src.get("SONORA_R2_BUCKET") or "").strip(),
            endpoint_url=(src.get("SONORA_R2_ENDPOINT_URL") or "").strip(),
            region=(src.get("SONORA_R2_REGION") or "auto").strip() or "auto",
            key_prefix=key_prefix,
        )
        return raw_cfg.validated()

    def safe_summary(self) -> dict[str, Any]:
        return {
            "bucket": self.bucket,
            "endpoint_url": self.endpoint_url,
            "region": self.region,
            "key_prefix": self.key_prefix,
            "multipart_threshold_bytes": self.multipart_threshold_bytes,
            "multipart_part_size_bytes": self.multipart_part_size_bytes,
            "max_retries": self.max_retries,
            "access_key_configured": bool(self.access_key_id),
            "secret_key_configured": bool(self.secret_access_key),
        }

    def __repr__(self) -> str:
        return (
            f"R2Config(bucket={self.bucket!r}, endpoint_url={self.endpoint_url!r}, "
            f"region={self.region!r}, key_prefix={self.key_prefix!r}, credentials='[REDACTED]')"
        )

    def __str__(self) -> str:
        return self.__repr__()


class R2ObjectStorageAdapter(ObjectStorageAdapter):
    """Implementación real S3-compatible para Cloudflare R2 que cumple `ObjectStorageAdapter`."""

    SHA256_META_KEY = "sonora-sha256"

    def __init__(
        self,
        config: R2Config,
        *,
        s3_client: Any | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        jitter_fn: Callable[[float, float], float] | None = None,
    ) -> None:
        self.config = config.validated()
        self._sleep = sleep_fn or time.sleep
        self._jitter = jitter_fn or random.uniform
        self._secrets_mask = (self.config.access_key_id, self.config.secret_access_key)
        self._client = s3_client if s3_client is not None else self._build_boto3_client()
        self.metrics: dict[str, int] = {
            "retries": 0,
            "multipart_uploads": 0,
            "multipart_aborts": 0,
        }

    def _build_boto3_client(self) -> Any:
        try:
            import boto3
            from botocore.config import Config as BotocoreConfig
        except ImportError as exc:
            raise StorageConfigurationError(
                "El paquete 'boto3' es obligatorio para usar R2ObjectStorageAdapter en modo real."
            ) from exc

        boto_cfg = BotocoreConfig(
            region_name=self.config.region,
            signature_version="s3v4",
            connect_timeout=self.config.connect_timeout_sec,
            read_timeout=self.config.read_timeout_sec,
            retries={"max_attempts": 1, "mode": "standard"},  # Reintentos controlados explícitamente por el adaptador
            s3={"addressing_style": "path"},
        )
        return boto3.client(
            "s3",
            endpoint_url=self.config.endpoint_url,
            aws_access_key_id=self.config.access_key_id,
            aws_secret_access_key=self.config.secret_access_key,
            region_name=self.config.region,
            config=boto_cfg,
        )

    def _normalize_logical_key(self, key: str) -> str:
        clean = (key or "").strip().lstrip("/").replace("\\", "/")
        if not clean or ".." in clean.split("/"):
            raise ValueError(f"Clave de objeto inválida: {key!r}")
        return clean

    def _to_remote_key(self, key: str) -> str:
        logical = self._normalize_logical_key(key)
        if self.config.key_prefix:
            return f"{self.config.key_prefix}/{logical}"
        return logical

    def _from_remote_key(self, remote_key: str) -> str | None:
        clean = (remote_key or "").lstrip("/")
        if self.config.key_prefix:
            prefix_slash = f"{self.config.key_prefix}/"
            if not clean.startswith(prefix_slash):
                return None
            return clean[len(prefix_slash) :]
        return clean

    def _classify_error(self, exc: Exception, *, operation: str, key: str = "") -> Exception:
        if isinstance(
            exc,
            (
                StorageConfigurationError,
                StorageAuthenticationError,
                StoragePermissionError,
                StorageNotFoundError,
                StorageTransientError,
                StorageIntegrityError,
                StorageUploadError,
            ),
        ):
            return exc

        resp = getattr(exc, "response", None)
        if isinstance(resp, dict):
            err_info = resp.get("Error") or {}
            code = str(err_info.get("Code") or "")
            status = int((resp.get("ResponseMetadata") or {}).get("HTTPStatusCode") or 0)
            safe_detail = _sanitize_r2_message(str(err_info.get("Message") or code or exc), self._secrets_mask)

            if code in ("NoSuchKey", "NotFound", "404") or status == 404:
                if code == "NoSuchBucket":
                    return StorageConfigurationError(
                        f"Bucket R2 '{self.config.bucket}' no existe ({operation}): {safe_detail}"
                    )
                return StorageNotFoundError(f"Objeto '{key}' no encontrado en R2 ({operation}).")
            if code == "NoSuchBucket":
                return StorageConfigurationError(
                    f"Bucket R2 '{self.config.bucket}' no existe ({operation}): {safe_detail}"
                )
            if code in ("InvalidAccessKeyId", "SignatureDoesNotMatch", "ExpiredToken", "InvalidToken", "Unauthorized") or status == 401:
                return StorageAuthenticationError(
                    f"Error de autenticación R2 ({operation}, HTTP {status or 401}): {safe_detail}"
                )
            if code in ("AccessDenied", "Forbidden", "AccountProblem") or status == 403:
                return StoragePermissionError(
                    f"Permisos insuficientes en R2 ({operation}, HTTP 403): {safe_detail}"
                )
            if status in (429, 500, 502, 503, 504) or code in (
                "SlowDown",
                "Throttling",
                "ThrottlingException",
                "RequestTimeout",
                "InternalError",
                "ServiceUnavailable",
            ):
                return StorageTransientError(
                    f"Error transitorio de R2 ({operation}, HTTP {status}, code={code}): {safe_detail}"
                )
            return StorageUploadError(f"Error S3/R2 en {operation} (HTTP {status}, code={code}): {safe_detail}")

        if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
            return StorageTransientError(
                f"Error temporal de red en R2 ({operation}): {_sanitize_r2_message(str(exc), self._secrets_mask)}"
            )
        cls_name = type(exc).__name__
        if any(tok in cls_name for tok in ("Timeout", "Connection", "Endpoint", "ReadTimeout", "ConnectTimeout")):
            return StorageTransientError(
                f"Error temporal de conectividad en R2 ({operation}, {cls_name}): {_sanitize_r2_message(str(exc), self._secrets_mask)}"
            )
        return StorageUploadError(
            f"Error inesperado en R2 ({operation}, {cls_name}): {_sanitize_r2_message(str(exc), self._secrets_mask)}"
        )

    def _execute_with_retry(self, operation: str, key: str, fn: Callable[[], Any]) -> Any:
        attempt = 0
        while True:
            try:
                return fn()
            except Exception as exc:
                classified = self._classify_error(exc, operation=operation, key=key)
                if not isinstance(classified, StorageTransientError) or attempt >= self.config.max_retries:
                    raise classified from exc
                attempt += 1
                self.metrics["retries"] += 1
                delay = min(self.config.max_backoff_sec, self.config.base_backoff_sec * (2 ** (attempt - 1)))
                jitter = self._jitter(0.0, delay * 0.25)
                self._sleep(delay + jitter)

    @staticmethod
    def _parse_last_modified(val: Any) -> float:
        if isinstance(val, (int, float)):
            return float(val)
        if isinstance(val, dt.datetime):
            return val.timestamp()
        return time.time()

    @staticmethod
    def _normalize_etag(raw: Any) -> str:
        return str(raw or "").strip().strip('"')

    def _guard_immutable_overwrite(self, logical_key: str, new_sha256: str) -> None:
        if not self.config.protect_immutable_checkpoints:
            return
        if not _IMMUTABLE_CHECKPOINT_RE.match(logical_key):
            return
        existing = self.head_object(logical_key)
        if existing is None:
            return
        # Permitir reintento idéntico del mismo contenido, pero impedir sobrescritura con contenido distinto
        if existing.sha256 and existing.sha256 == new_sha256:
            return
        raise StorageIntegrityError(
            f"Intento de sobrescribir checkpoint inmutable '{logical_key}' bloqueado por protección de generación."
        )

    def put_bytes(
        self,
        key: str,
        data: bytes,
        content_type: str = "application/octet-stream",
        metadata: dict[str, str] | None = None,
    ) -> ObjectMeta:
        logical_key = self._normalize_logical_key(key)
        remote_key = self._to_remote_key(logical_key)
        sha = hashlib.sha256(data).hexdigest()
        self._guard_immutable_overwrite(logical_key, sha)

        s3_meta = {str(k).lower(): str(v) for k, v in (metadata or {}).items()}
        s3_meta[self.SHA256_META_KEY] = sha

        resp = self._execute_with_retry(
            "put_object",
            logical_key,
            lambda: self._client.put_object(
                Bucket=self.config.bucket,
                Key=remote_key,
                Body=data,
                ContentType=content_type,
                Metadata=s3_meta,
            ),
        )
        etag = self._normalize_etag((resp or {}).get("ETag"))
        return ObjectMeta(
            key=logical_key,
            size_bytes=len(data),
            sha256=sha,
            etag=etag,
            content_type=content_type,
            updated_at=time.time(),
            metadata=s3_meta,
        )

    def put_json(self, key: str, payload: dict[str, Any]) -> ObjectMeta:
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return self.put_bytes(key, raw, content_type="application/json")

    def put_file_streaming(
        self,
        key: str,
        src_path: Path,
        content_type: str = "application/octet-stream",
        chunk_size: int = 1024 * 1024,
        metadata: dict[str, str] | None = None,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> ObjectMeta:
        logical_key = self._normalize_logical_key(key)
        src = Path(src_path)
        if not src.is_file():
            raise FileNotFoundError(f"Archivo local inexistente para carga a R2: {src}")
        file_size = src.stat().st_size

        # Calcular SHA-256 real por streaming antes de subir (memoria acotada O(chunk_size))
        hasher = hashlib.sha256()
        with src.open("rb") as fin:
            while True:
                if cancel_check is not None and cancel_check():
                    raise StorageUploadError(f"Carga cancelada antes de iniciar transferencia para '{logical_key}'.")
                buf = fin.read(max(4096, int(chunk_size)))
                if not buf:
                    break
                hasher.update(buf)
        sha = hasher.hexdigest()
        self._guard_immutable_overwrite(logical_key, sha)

        if file_size <= self.config.multipart_threshold_bytes:
            return self._put_file_single(logical_key, src, file_size, sha, content_type, metadata, cancel_check)
        return self._put_file_multipart(logical_key, src, file_size, sha, content_type, metadata, cancel_check)

    def _put_file_single(
        self,
        logical_key: str,
        src: Path,
        file_size: int,
        sha: str,
        content_type: str,
        metadata: dict[str, str] | None,
        cancel_check: Callable[[], bool] | None,
    ) -> ObjectMeta:
        remote_key = self._to_remote_key(logical_key)
        s3_meta = {str(k).lower(): str(v) for k, v in (metadata or {}).items()}
        s3_meta[self.SHA256_META_KEY] = sha

        def _op() -> Any:
            if cancel_check is not None and cancel_check():
                raise StorageUploadError(f"Carga cancelada para '{logical_key}'.")
            with src.open("rb") as fin:
                return self._client.put_object(
                    Bucket=self.config.bucket,
                    Key=remote_key,
                    Body=fin,
                    ContentLength=file_size,
                    ContentType=content_type,
                    Metadata=s3_meta,
                )

        resp = self._execute_with_retry("put_object_stream", logical_key, _op)
        return ObjectMeta(
            key=logical_key,
            size_bytes=file_size,
            sha256=sha,
            etag=self._normalize_etag((resp or {}).get("ETag")),
            content_type=content_type,
            updated_at=time.time(),
            metadata=s3_meta,
        )

    def _put_file_multipart(
        self,
        logical_key: str,
        src: Path,
        file_size: int,
        sha: str,
        content_type: str,
        metadata: dict[str, str] | None,
        cancel_check: Callable[[], bool] | None,
    ) -> ObjectMeta:
        remote_key = self._to_remote_key(logical_key)
        s3_meta = {str(k).lower(): str(v) for k, v in (metadata or {}).items()}
        s3_meta[self.SHA256_META_KEY] = sha
        part_size = self.config.multipart_part_size_bytes

        create_resp = self._execute_with_retry(
            "create_multipart_upload",
            logical_key,
            lambda: self._client.create_multipart_upload(
                Bucket=self.config.bucket,
                Key=remote_key,
                ContentType=content_type,
                Metadata=s3_meta,
            ),
        )
        upload_id = str((create_resp or {}).get("UploadId") or "")
        if not upload_id:
            raise StorageUploadError(f"R2 no devolvió UploadId al iniciar multipart para '{logical_key}'.")
        self.metrics["multipart_uploads"] += 1

        parts: list[dict[str, Any]] = []
        completed = False
        try:
            with src.open("rb") as fin:
                part_number = 1
                while True:
                    if cancel_check is not None and cancel_check():
                        raise StorageUploadError(
                            f"Carga multipart cancelada en parte {part_number} para '{logical_key}'."
                        )
                    chunk = fin.read(part_size)
                    if not chunk:
                        break
                    p_num = part_number
                    p_data = chunk
                    up_resp = self._execute_with_retry(
                        f"upload_part_{p_num}",
                        logical_key,
                        lambda pn=p_num, pd=p_data: self._client.upload_part(
                            Bucket=self.config.bucket,
                            Key=remote_key,
                            UploadId=upload_id,
                            PartNumber=pn,
                            Body=pd,
                        ),
                    )
                    p_etag = self._normalize_etag((up_resp or {}).get("ETag"))
                    if not p_etag:
                        raise StorageUploadError(
                            f"Respuesta incompleta de R2: falta ETag en parte {p_num} de '{logical_key}'."
                        )
                    parts.append({"ETag": p_etag, "PartNumber": p_num})
                    part_number += 1

            comp_resp = self._execute_with_retry(
                "complete_multipart_upload",
                logical_key,
                lambda: self._client.complete_multipart_upload(
                    Bucket=self.config.bucket,
                    Key=remote_key,
                    UploadId=upload_id,
                    MultipartUpload={"Parts": parts},
                ),
            )
            completed = True
        except Exception:
            if not completed:
                self._abort_multipart_safely(remote_key, upload_id)
            raise

        # Verificación posterior obligatoria: NO asumir que CompleteMultipartUpload implica integridad
        if self.config.verify_after_multipart:
            head = self.head_object(logical_key)
            if head is None or head.size_bytes != file_size:
                raise StorageIntegrityError(
                    f"Verificación posterior a multipart fallida para '{logical_key}': "
                    f"esperado={file_size} bytes, recibido={head.size_bytes if head else None}."
                )
            if not self.verify_object_sha256_streaming(logical_key, sha):
                raise StorageIntegrityError(
                    f"Verificación SHA-256 posterior a multipart fallida para '{logical_key}'."
                )

        return ObjectMeta(
            key=logical_key,
            size_bytes=file_size,
            sha256=sha,
            etag=self._normalize_etag((comp_resp or {}).get("ETag")),
            content_type=content_type,
            updated_at=time.time(),
            metadata=s3_meta,
        )

    def _abort_multipart_safely(self, remote_key: str, upload_id: str) -> None:
        try:
            self._client.abort_multipart_upload(
                Bucket=self.config.bucket,
                Key=remote_key,
                UploadId=upload_id,
            )
            self.metrics["multipart_aborts"] += 1
        except Exception:
            # Mejor esfuerzo: nunca ocultar la excepción principal ni filtrar secretos
            pass

    def get_bytes(self, key: str) -> bytes | None:
        logical_key = self._normalize_logical_key(key)
        remote_key = self._to_remote_key(logical_key)
        try:
            resp = self._execute_with_retry(
                "get_object",
                logical_key,
                lambda: self._client.get_object(Bucket=self.config.bucket, Key=remote_key),
            )
        except StorageNotFoundError:
            return None

        body = (resp or {}).get("Body")
        if body is None:
            raise StorageIntegrityError(f"Respuesta get_object sin Body para '{logical_key}'.")
        try:
            data = body.read()
        finally:
            close_fn = getattr(body, "close", None)
            if callable(close_fn):
                close_fn()
        return bytes(data)

    def get_json(self, key: str) -> dict[str, Any] | None:
        raw = self.get_bytes(key)
        if raw is None:
            return None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise CorruptStoredObjectError(f"Objeto JSON corrupto en R2 clave '{key}': {exc}") from exc
        if not isinstance(parsed, dict):
            raise CorruptStoredObjectError(f"Objeto JSON inválido en R2 clave '{key}': se esperaba dict.")
        return parsed

    def verify_object_sha256_streaming(
        self,
        key: str,
        expected_sha256: str,
        chunk_size: int = 1024 * 1024,
    ) -> bool:
        """Verifica SHA-256 leyendo el contenido real por streaming (jamás confía solo en ETag o metadata)."""
        logical_key = self._normalize_logical_key(key)
        remote_key = self._to_remote_key(logical_key)
        try:
            resp = self._execute_with_retry(
                "get_object_verify_sha256",
                logical_key,
                lambda: self._client.get_object(Bucket=self.config.bucket, Key=remote_key),
            )
        except StorageNotFoundError:
            return False

        body = (resp or {}).get("Body")
        if body is None:
            return False
        hasher = hashlib.sha256()
        try:
            while True:
                buf = body.read(max(4096, int(chunk_size)))
                if not buf:
                    break
                hasher.update(buf)
        finally:
            close_fn = getattr(body, "close", None)
            if callable(close_fn):
                close_fn()
        return hasher.hexdigest() == expected_sha256

    def copy_to_file_streaming(
        self,
        key: str,
        dst_path: Path,
        chunk_size: int = 1024 * 1024,
    ) -> bool:
        logical_key = self._normalize_logical_key(key)
        remote_key = self._to_remote_key(logical_key)
        try:
            resp = self._execute_with_retry(
                "get_object_copy_stream",
                logical_key,
                lambda: self._client.get_object(Bucket=self.config.bucket, Key=remote_key),
            )
        except StorageNotFoundError:
            return False

        body = (resp or {}).get("Body")
        if body is None:
            return False
        dst = Path(dst_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f".{dst.name}.r2.part")
        try:
            with tmp.open("wb") as fout:
                while True:
                    buf = body.read(max(4096, int(chunk_size)))
                    if not buf:
                        break
                    fout.write(buf)
            os.replace(tmp, dst)
            return True
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        finally:
            close_fn = getattr(body, "close", None)
            if callable(close_fn):
                close_fn()

    def head_object(self, key: str) -> ObjectMeta | None:
        logical_key = self._normalize_logical_key(key)
        remote_key = self._to_remote_key(logical_key)
        try:
            resp = self._execute_with_retry(
                "head_object",
                logical_key,
                lambda: self._client.head_object(Bucket=self.config.bucket, Key=remote_key),
            )
        except StorageNotFoundError:
            return None

        raw_meta = {str(k).lower(): str(v) for k, v in ((resp or {}).get("Metadata") or {}).items()}
        # NUNCA copiar ETag como SHA-256: ETag en S3/R2 es MD5 o multipart-etag, NO SHA-256
        declared_sha = raw_meta.get(self.SHA256_META_KEY, "")
        return ObjectMeta(
            key=logical_key,
            size_bytes=int((resp or {}).get("ContentLength") or 0),
            sha256=declared_sha,
            etag=self._normalize_etag((resp or {}).get("ETag")),
            content_type=str((resp or {}).get("ContentType") or "application/octet-stream"),
            updated_at=self._parse_last_modified((resp or {}).get("LastModified")),
            metadata=raw_meta,
        )

    def exists(self, key: str) -> bool:
        return self.head_object(key) is not None

    def delete(self, key: str) -> bool:
        logical_key = self._normalize_logical_key(key)
        remote_key = self._to_remote_key(logical_key)
        if self.config.key_prefix and not remote_key.startswith(f"{self.config.key_prefix}/"):
            raise StoragePermissionError(f"Eliminación fuera del prefijo autorizado rechazada: '{logical_key}'.")
        # S3/R2 delete_object es idempotente; errores 403/401 se propagan explícitamente
        self._execute_with_retry(
            "delete_object",
            logical_key,
            lambda: self._client.delete_object(Bucket=self.config.bucket, Key=remote_key),
        )
        return True

    def list_keys(self, prefix: str = "") -> list[str]:
        clean_prefix = (prefix or "").strip().lstrip("/").replace("\\", "/")
        if ".." in clean_prefix.split("/"):
            raise ValueError(f"Prefijo inválido: {prefix!r}")
        if self.config.key_prefix:
            remote_prefix = f"{self.config.key_prefix}/{clean_prefix}" if clean_prefix else f"{self.config.key_prefix}/"
        else:
            remote_prefix = clean_prefix

        keys: list[str] = []
        continuation: str | None = None
        while True:
            kwargs: dict[str, Any] = {
                "Bucket": self.config.bucket,
                "Prefix": remote_prefix,
            }
            if continuation:
                kwargs["ContinuationToken"] = continuation
            resp = self._execute_with_retry(
                "list_objects_v2",
                clean_prefix,
                lambda kw=dict(kwargs): self._client.list_objects_v2(**kw),
            )
            for item in (resp or {}).get("Contents") or []:
                rkey = str(item.get("Key") or "")
                logical = self._from_remote_key(rkey)
                if not logical:
                    continue
                basename = logical.rsplit("/", 1)[-1]
                if basename.endswith(".part") or basename.endswith(".meta.json"):
                    continue
                if not clean_prefix or logical.startswith(clean_prefix):
                    keys.append(logical)
            if not (resp or {}).get("IsTruncated"):
                break
            next_tok = (resp or {}).get("NextContinuationToken")
            if not next_tok or next_tok == continuation:
                break
            continuation = str(next_tok)

        keys.sort()
        return keys


def create_object_storage_adapter(
    *,
    local_root: Path,
    backend_override: str | None = None,
    env: dict[str, str] | None = None,
    r2_key_prefix: str = "",
) -> ObjectStorageAdapter:
    """Factory explícita de almacenamiento de objetos (Fase 3.5D).

    - Por defecto (`SONORA_OBJECT_STORAGE_BACKEND` ausente o `"local"`): SIEMPRE usa
      `LocalSimulatedObjectStorage`. Jamás activa R2 automáticamente solo por detectar
      variables `SONORA_R2_*`.
    - Solo si `SONORA_OBJECT_STORAGE_BACKEND="r2"` (o `backend_override="r2"`):
      valida `R2Config.from_env()` y construye `R2ObjectStorageAdapter`.
    """
    src = env if env is not None else os.environ
    mode = (backend_override if backend_override is not None else (src.get("SONORA_OBJECT_STORAGE_BACKEND") or "local")).strip().lower()
    if mode in ("", "local"):
        return LocalSimulatedObjectStorage(local_root)
    if mode == "r2":
        cfg = R2Config.from_env(src, key_prefix=r2_key_prefix)
        return R2ObjectStorageAdapter(cfg)
    raise StorageConfigurationError(
        f"SONORA_OBJECT_STORAGE_BACKEND inválido: '{mode}'. Valores soportados: 'local', 'r2'."
    )
