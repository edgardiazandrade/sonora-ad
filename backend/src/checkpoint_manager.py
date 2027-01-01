"""Gestor de checkpoints por bloque de Gemini con verificación de lectura, idempotencia y recuperación (Fase 3.3)."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Any, Callable

from pydantic import BaseModel, Field, ValidationError

from src.durable_storage import (
    CorruptStoredObjectError,
    DurableJobRecord,
    DurableJobState,
    DurableJobStore,
    ObjectStorageAdapter,
    emit_pipeline_event,
)
from src.lease_coordinator import (
    FencingTokenMismatchError,
    Lease,
    LeaseAcquisitionResult,
    LeaseCoordinator,
    LeaseExpiredError,
    LeaseLostError,
)
from src.state_repository import CheckpointReference, StateRepository


class BlockSpec(BaseModel):
    block_index: int
    start_sec: float
    end_sec: float


class BlockCheckpoint(BaseModel):
    block_id: str
    job_id: str
    work_id: str
    proxy_sha256: str
    params_fingerprint: str = ""
    block_index: int
    start_sec: float
    end_sec: float
    model_used: str = ""
    validation_status: str = "VALID"  # "VALID" | "FAILED"
    result_json: dict[str, Any] = Field(default_factory=dict)
    completed_at: float = Field(default_factory=time.time)
    error: str | None = None
    fencing_token: int = 0
    schema_version: int = 1


class RecoveryRunResult(BaseModel):
    job_id: str
    final_state: DurableJobState
    reused_blocks: list[int] = Field(default_factory=list)
    executed_blocks: list[int] = Field(default_factory=list)
    failed_blocks: list[int] = Field(default_factory=list)
    manifest_key: str | None = None
    error: str | None = None


class _LocalLease(BaseModel):
    worker_id: str
    acquired_at: float
    expires_at: float


class GeminiCheckpointManager:
    """Coordina checkpoints durables por bloque de Gemini siguiendo la secuencia obligatoria:

    1. Gemini termina un bloque.
    2. Validar respuesta.
    3. Guardar resultado en almacenamiento durable (clave inmutable por generación).
    4. Verificar que el objeto existe y puede leerse íntegramente.
    5. Registrar referencia autoritativa en StateRepository validando fencing_token.
    6. Persistir BLOCK_COMPLETED y continuar con el siguiente bloque.
    """

    DEFAULT_JOB_LEASE_TTL_SEC: float = 120.0
    DEFAULT_BLOCK_LEASE_TTL_SEC: float = 120.0

    def __init__(
        self,
        storage: ObjectStorageAdapter,
        job_store: DurableJobStore,
        *,
        state_repository: StateRepository | None = None,
        lease_coordinator: LeaseCoordinator | None = None,
        job_lease_ttl_sec: float = DEFAULT_JOB_LEASE_TTL_SEC,
        block_lease_ttl_sec: float = DEFAULT_BLOCK_LEASE_TTL_SEC,
    ) -> None:
        self.storage = storage
        self.job_store = job_store
        self.state_repository = state_repository
        self.lease_coordinator: LeaseCoordinator | None = lease_coordinator or (
            getattr(state_repository, "leases", None) if state_repository is not None else None
        )
        self.job_lease_ttl_sec = max(0.05, float(job_lease_ttl_sec))
        self.block_lease_ttl_sec = max(0.05, float(block_lease_ttl_sec))
        self._lease_lock = threading.RLock()
        self._active_leases: dict[str, _LocalLease] = {}  # block_id -> _LocalLease
        self._job_leases: dict[str, _LocalLease] = {}     # legado si no se inyecta lease_coordinator
        self._worker_leases: dict[tuple[str, str], Lease] = {}  # (job_id, worker_id) -> Lease vigente

    @staticmethod
    def build_params_fingerprint(
        mode: str = "both",
        extended_ad: bool = False,
        analysis_fps: float = 1.0,
        general_video: bool = False,
    ) -> str:
        return f"m={mode}|ext={int(bool(extended_ad))}|fps={analysis_fps:g}|gen={int(bool(general_video))}"

    def acquire_job_lease_token(
        self,
        job_id: str,
        worker_id: str,
        *,
        ttl_sec: float | None = None,
        now_ts: float | None = None,
        events_sink: list[dict[str, Any]] | None = None,
    ) -> LeaseAcquisitionResult:
        """Adquiere un lease formal con `lease_id` y `fencing_token` monotónico vía `LeaseCoordinator`."""
        ttl = max(0.05, float(ttl_sec)) if ttl_sec is not None else self.job_lease_ttl_sec
        if self.lease_coordinator is not None:
            prev_ft = self.lease_coordinator.current_fencing_token(job_id)
            res = self.lease_coordinator.acquire(job_id, worker_id, ttl_sec=ttl, now_ts=now_ts)
            if res.acquired and res.lease is not None:
                with self._lease_lock:
                    self._worker_leases[(job_id, worker_id)] = res.lease
                if prev_ft > 0:
                    emit_pipeline_event(
                        "LEASE_RECLAIMED",
                        job_id=job_id,
                        events_sink=events_sink,
                        new_worker=worker_id,
                        fencing_token=res.lease.fencing_token,
                    )
            return res
        # Respaldo legado solo si no se inyectó LeaseCoordinator
        ok = self.acquire_job_lease(job_id, worker_id, ttl_sec=ttl, now_ts=now_ts, events_sink=events_sink)
        if not ok:
            return LeaseAcquisitionResult(acquired=False, rejection_reason="lease_held_by_other_worker")
        now = now_ts if now_ts is not None else time.monotonic()
        synthetic = Lease(
            job_id=job_id,
            worker_id=worker_id,
            lease_id=f"legacy-{job_id}-{worker_id}",
            fencing_token=1,
            acquired_at=now,
            heartbeat_at=now,
            expires_at=now + ttl,
        )
        return LeaseAcquisitionResult(acquired=True, lease=synthetic, rejection_reason=None)

    def acquire_job_lease(
        self,
        job_id: str,
        worker_id: str,
        *,
        ttl_sec: float | None = None,
        now_ts: float | None = None,
        events_sink: list[dict[str, Any]] | None = None,
    ) -> bool:
        """Exclusión mutua por trabajo (delega a `LeaseCoordinator` cuando está configurado)."""
        if self.lease_coordinator is not None:
            with self._lease_lock:
                existing = self._worker_leases.get((job_id, worker_id))
            if existing is not None:
                renewed = self.lease_coordinator.renew(
                    job_id,
                    worker_id,
                    existing.lease_id,
                    existing.fencing_token,
                    ttl_sec=ttl_sec or self.job_lease_ttl_sec,
                    now_ts=now_ts,
                )
                if renewed.acquired and renewed.lease is not None:
                    with self._lease_lock:
                        self._worker_leases[(job_id, worker_id)] = renewed.lease
                    return True
            res = self.acquire_job_lease_token(
                job_id,
                worker_id,
                ttl_sec=ttl_sec,
                now_ts=now_ts,
                events_sink=events_sink,
            )
            return res.acquired

        now = now_ts if now_ts is not None else time.monotonic()
        ttl = max(0.05, float(ttl_sec)) if ttl_sec is not None else self.job_lease_ttl_sec
        with self._lease_lock:
            existing = self._job_leases.get(job_id)
            if existing is not None:
                if existing.worker_id == worker_id:
                    self._job_leases[job_id] = _LocalLease(
                        worker_id=worker_id,
                        acquired_at=existing.acquired_at,
                        expires_at=now + ttl,
                    )
                    return True
                if now < existing.expires_at:
                    return False
                emit_pipeline_event(
                    "LEASE_RECLAIMED",
                    job_id=job_id,
                    events_sink=events_sink,
                    previous_worker=existing.worker_id,
                    new_worker=worker_id,
                )
            self._job_leases[job_id] = _LocalLease(
                worker_id=worker_id,
                acquired_at=now,
                expires_at=now + ttl,
            )
            return True

    def is_job_lease_owner(
        self,
        job_id: str,
        worker_id: str,
        *,
        lease_id: str | None = None,
        fencing_token: int | None = None,
        now_ts: float | None = None,
    ) -> bool:
        if self.lease_coordinator is not None:
            if lease_id is not None and fencing_token is not None:
                return self.lease_coordinator.validate(
                    job_id,
                    worker_id,
                    lease_id,
                    fencing_token,
                    now_ts=now_ts,
                )
            with self._lease_lock:
                tracked = self._worker_leases.get((job_id, worker_id))
            if tracked is not None and lease_id is None and fencing_token is None:
                return self.lease_coordinator.validate(
                    job_id,
                    worker_id,
                    tracked.lease_id,
                    tracked.fencing_token,
                    now_ts=now_ts,
                )
            return self.lease_coordinator.is_owner(
                job_id,
                worker_id,
                lease_id=lease_id,
                fencing_token=fencing_token,
                now_ts=now_ts,
            )
        now = now_ts if now_ts is not None else time.monotonic()
        with self._lease_lock:
            existing = self._job_leases.get(job_id)
            return existing is not None and existing.worker_id == worker_id and now < existing.expires_at

    def renew_job_lease(
        self,
        job_id: str,
        worker_id: str,
        *,
        lease_id: str | None = None,
        fencing_token: int | None = None,
        ttl_sec: float | None = None,
        now_ts: float | None = None,
    ) -> bool:
        if self.lease_coordinator is not None:
            eff_lid = lease_id
            eff_ft = fencing_token
            if eff_lid is None or eff_ft is None:
                with self._lease_lock:
                    tracked = self._worker_leases.get((job_id, worker_id))
                if tracked is None:
                    return False
                eff_lid = tracked.lease_id
                eff_ft = tracked.fencing_token
            res = self.lease_coordinator.renew(
                job_id,
                worker_id,
                eff_lid,
                eff_ft,
                ttl_sec=ttl_sec or self.job_lease_ttl_sec,
                now_ts=now_ts,
            )
            if res.acquired and res.lease is not None:
                with self._lease_lock:
                    self._worker_leases[(job_id, worker_id)] = res.lease
                return True
            return False

        now = now_ts if now_ts is not None else time.monotonic()
        ttl = max(0.05, float(ttl_sec)) if ttl_sec is not None else self.job_lease_ttl_sec
        with self._lease_lock:
            existing = self._job_leases.get(job_id)
            if existing is None or existing.worker_id != worker_id or now >= existing.expires_at:
                return False
            self._job_leases[job_id] = _LocalLease(
                worker_id=worker_id,
                acquired_at=existing.acquired_at,
                expires_at=now + ttl,
            )
            return True

    def has_active_job_lease(self, job_id: str, *, now_ts: float | None = None) -> bool:
        if self.lease_coordinator is not None:
            return self.lease_coordinator.get_active_lease(job_id, now_ts=now_ts) is not None
        now = now_ts if now_ts is not None else time.monotonic()
        with self._lease_lock:
            existing = self._job_leases.get(job_id)
            return existing is not None and now < existing.expires_at

    def release_job_lease(
        self,
        job_id: str,
        worker_id: str,
        *,
        lease_id: str | None = None,
        fencing_token: int | None = None,
    ) -> bool:
        if self.lease_coordinator is not None:
            with self._lease_lock:
                tracked = self._worker_leases.pop((job_id, worker_id), None)
            eff_lid = lease_id or (tracked.lease_id if tracked is not None else None)
            eff_ft = fencing_token if fencing_token is not None else (tracked.fencing_token if tracked is not None else None)
            if eff_lid is None or eff_ft is None:
                return False
            return self.lease_coordinator.release(job_id, worker_id, eff_lid, eff_ft)

        with self._lease_lock:
            existing = self._job_leases.get(job_id)
            if existing is not None and existing.worker_id == worker_id:
                self._job_leases.pop(job_id, None)
                return True
            return False

    @staticmethod
    def build_block_id(
        job_id: str,
        proxy_sha256: str,
        block_index: int,
        start_sec: float,
        end_sec: float,
    ) -> str:
        short_hash = (proxy_sha256 or "nohash")[:16]
        return f"{job_id}_{short_hash}_b{block_index:03d}_{start_sec:.2f}_{end_sec:.2f}"

    @staticmethod
    def block_object_key(job_id: str, block_id: str, *, fencing_token: int = 0) -> str:
        if fencing_token > 0:
            return f"jobs/{job_id}/blocks/{block_id}_g{int(fencing_token)}.json"
        return f"jobs/{job_id}/blocks/{block_id}.json"

    @staticmethod
    def script_artifact_object_key(job_id: str, stage: str, params_fingerprint: str = "") -> str:
        """Clave durable determinista para el guion consolidado o pulido es-MX."""
        safe_stage = "polished" if str(stage).strip().lower() == "polished" else "consolidated"
        fp_hash = hashlib.sha256((params_fingerprint or "default").encode("utf-8")).hexdigest()[:16]
        return f"jobs/{job_id}/scripts/{safe_stage}_{fp_hash}.json"

    def save_script_artifact(
        self,
        *,
        job: DurableJobRecord,
        stage: str,
        script_dict: dict[str, Any],
        params_fingerprint: str = "",
        worker_id: str | None = None,
        require_job_lease: bool = False,
        lease_id: str | None = None,
        fencing_token: int = 0,
        now_ts: float | None = None,
        events_sink: list[dict[str, Any]] | None = None,
    ) -> str:
        """Persiste y verifica por SHA-256 el guion consolidado o pulido es-MX antes de alinear/exportar."""
        safe_stage = str(stage).strip().lower()
        if safe_stage not in ("consolidated", "polished"):
            raise ValueError(f"Etapa de artefacto de guion inválida: '{stage}'.")
        ok, err = self.validate_gemini_block_payload(script_dict)
        if not ok:
            raise ValueError(f"Guion '{safe_stage}' inválido: {err}")

        if worker_id is not None and require_job_lease:
            if not self.is_job_lease_owner(
                job.job_id,
                worker_id,
                lease_id=lease_id,
                fencing_token=(fencing_token if fencing_token > 0 else None),
                now_ts=now_ts,
            ):
                if self.lease_coordinator is not None and fencing_token > 0:
                    cur_ft = self.lease_coordinator.current_fencing_token(job.job_id)
                    if cur_ft != fencing_token:
                        raise FencingTokenMismatchError(
                            f"Worker '{worker_id}' tiene fencing_token obsoleto ({fencing_token} != {cur_ft}) "
                            f"al guardar artefacto '{safe_stage}' de '{job.job_id}'."
                        )
                raise LeaseLostError(
                    f"Worker '{worker_id}' perdió el job lease de '{job.job_id}' al guardar artefacto '{safe_stage}'."
                )

        canonical_bytes = json.dumps(
            script_dict, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        payload_sha256 = hashlib.sha256(canonical_bytes).hexdigest()
        artifact = {
            "schema_version": 1,
            "job_id": job.job_id,
            "work_id": job.work_id,
            "proxy_sha256": job.proxy_sha256,
            "params_fingerprint": params_fingerprint,
            "stage": safe_stage,
            "payload_sha256": payload_sha256,
            "fencing_token": max(0, int(fencing_token or 0)),
            "saved_at": time.time(),
            "script": script_dict,
        }
        key = self.script_artifact_object_key(job.job_id, safe_stage, params_fingerprint)
        obj_meta = self.storage.put_json(key, artifact)
        if not self.storage.exists(key):
            raise RuntimeError(f"Verificación fallida: el artefacto {key} no existe tras guardar.")
        if obj_meta.sha256 and not self.storage.verify_object_sha256_streaming(key, obj_meta.sha256):
            raise RuntimeError(f"Verificación fallida: SHA-256 inválido al releer artefacto {key}.")
        verified_raw = self.storage.get_json(key)
        if not isinstance(verified_raw, dict) or verified_raw.get("payload_sha256") != payload_sha256:
            raise RuntimeError(f"Verificación fallida: payload_sha256 no coincide en artefacto {key}.")
        event_name = "POLISHED_SCRIPT_SAVED" if safe_stage == "polished" else "CONSOLIDATED_SCRIPT_SAVED"
        emit_pipeline_event(
            event_name,
            job_id=job.job_id,
            events_sink=events_sink,
            stage=safe_stage,
            key=key,
            payload_sha256=payload_sha256[:16],
            segments=len(script_dict.get("segments") or []),
        )
        return key

    def load_valid_script_artifact(
        self,
        job_id: str,
        stage: str,
        expected_proxy_sha256: str,
        expected_params_fingerprint: str = "",
        *,
        events_sink: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Recupera y valida un artefacto durable de guion (consolidado o pulido es-MX)."""
        safe_stage = str(stage).strip().lower()
        if safe_stage not in ("consolidated", "polished"):
            return None
        key = self.script_artifact_object_key(job_id, safe_stage, expected_params_fingerprint)
        # A failed read must stop recovery before Gemini can be billed again.
        try:
            raw = self.storage.get_json(key)
            if raw is None:
                return None
        except CorruptStoredObjectError as exc:
            emit_pipeline_event(
                "SCRIPT_ARTIFACT_REJECTED",
                job_id=job_id,
                events_sink=events_sink,
                stage=safe_stage,
                key=key,
                reason=f"corrupt:{type(exc).__name__}",
            )
            return None
        if not isinstance(raw, dict):
            emit_pipeline_event("SCRIPT_ARTIFACT_REJECTED", job_id=job_id, events_sink=events_sink, stage=safe_stage, key=key, reason="not_object")
            return None
        if raw.get("job_id") != job_id:
            emit_pipeline_event("SCRIPT_ARTIFACT_REJECTED", job_id=job_id, events_sink=events_sink, stage=safe_stage, key=key, reason="job_id_mismatch")
            return None
        if expected_proxy_sha256 and raw.get("proxy_sha256") != expected_proxy_sha256:
            emit_pipeline_event("SCRIPT_ARTIFACT_REJECTED", job_id=job_id, events_sink=events_sink, stage=safe_stage, key=key, reason="proxy_sha256_mismatch")
            return None
        if expected_params_fingerprint and raw.get("params_fingerprint") != expected_params_fingerprint:
            emit_pipeline_event("SCRIPT_ARTIFACT_REJECTED", job_id=job_id, events_sink=events_sink, stage=safe_stage, key=key, reason="params_mismatch")
            return None
        if raw.get("stage") != safe_stage:
            emit_pipeline_event("SCRIPT_ARTIFACT_REJECTED", job_id=job_id, events_sink=events_sink, stage=safe_stage, key=key, reason="stage_mismatch")
            return None
        script_dict = raw.get("script")
        if not isinstance(script_dict, dict):
            emit_pipeline_event("SCRIPT_ARTIFACT_REJECTED", job_id=job_id, events_sink=events_sink, stage=safe_stage, key=key, reason="missing_script")
            return None
        ok, err = self.validate_gemini_block_payload(script_dict)
        if not ok:
            emit_pipeline_event("SCRIPT_ARTIFACT_REJECTED", job_id=job_id, events_sink=events_sink, stage=safe_stage, key=key, reason=err)
            return None
        expected_hash = str(raw.get("payload_sha256") or "")
        actual_hash = hashlib.sha256(
            json.dumps(script_dict, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if not expected_hash or actual_hash != expected_hash:
            emit_pipeline_event(
                "SCRIPT_ARTIFACT_REJECTED",
                job_id=job_id,
                events_sink=events_sink,
                stage=safe_stage,
                key=key,
                reason="payload_sha256_mismatch",
            )
            return None
        return script_dict

    def acquire_block_lease(
        self,
        block_id: str,
        worker_id: str,
        *,
        ttl_sec: float | None = None,
        now_ts: float | None = None,
    ) -> bool:
        """Impide que dos workers concurrentes procesen el mismo bloque simultáneamente (con expiración TTL)."""
        now = now_ts if now_ts is not None else time.monotonic()
        ttl = max(0.05, float(ttl_sec)) if ttl_sec is not None else self.block_lease_ttl_sec
        with self._lease_lock:
            existing = self._active_leases.get(block_id)
            if existing is not None:
                if existing.worker_id == worker_id:
                    self._active_leases[block_id] = _LocalLease(
                        worker_id=worker_id,
                        acquired_at=existing.acquired_at,
                        expires_at=now + ttl,
                    )
                    return True
                if now < existing.expires_at:
                    return False
            self._active_leases[block_id] = _LocalLease(
                worker_id=worker_id,
                acquired_at=now,
                expires_at=now + ttl,
            )
            return True

    def is_block_lease_owner(self, block_id: str, worker_id: str, *, now_ts: float | None = None) -> bool:
        now = now_ts if now_ts is not None else time.monotonic()
        with self._lease_lock:
            existing = self._active_leases.get(block_id)
            return existing is not None and existing.worker_id == worker_id and now < existing.expires_at

    def release_block_lease(self, block_id: str, worker_id: str) -> None:
        with self._lease_lock:
            existing = self._active_leases.get(block_id)
            if existing is not None and existing.worker_id == worker_id:
                self._active_leases.pop(block_id, None)

    @staticmethod
    def validate_gemini_block_payload(payload: dict[str, Any]) -> tuple[bool, str]:
        if not isinstance(payload, dict):
            return False, "La respuesta del bloque no es un objeto JSON válido."
        segments = payload.get("segments")
        if not isinstance(segments, list):
            return False, "Falta la lista 'segments' en la respuesta del bloque."
        for idx, seg in enumerate(segments):
            if not isinstance(seg, dict):
                return False, f"Segmento #{idx} inválido."
            if "text" not in seg or not isinstance(seg.get("text"), str):
                return False, f"Segmento #{idx} sin campo 'text' válido."
            start = seg.get("start_sec")
            end = seg.get("end_sec")
            if not isinstance(start, (int, float)) or not isinstance(end, (int, float)) or end < start:
                return False, f"Segmento #{idx} con marcas temporales inválidas."
        return True, ""

    def load_valid_completed_blocks(
        self,
        job_id: str,
        expected_proxy_sha256: str,
        expected_params_fingerprint: str = "",
        events_sink: list[dict[str, Any]] | None = None,
        allow_legacy_empty_fingerprint: bool = False,
    ) -> dict[int, BlockCheckpoint]:
        """Recupera y valida la integridad de todos los bloques completados de un trabajo.

        Cuando `state_repository` está configurado, prioriza las referencias autoritativas
        registradas en `StateRepository` y rechaza objetos huérfanos con `fencing_token > 0`
        que no hayan sido confirmados autoritativamente.
        """
        valid_blocks: dict[int, BlockCheckpoint] = {}

        def _validate_cp(cp: BlockCheckpoint, *, key: str) -> bool:
            if cp.job_id != job_id:
                emit_pipeline_event("CHECKPOINT_REJECTED", job_id=job_id, block_id=cp.block_id, events_sink=events_sink, reason="job_id_mismatch")
                return False
            if expected_proxy_sha256 and cp.proxy_sha256 != expected_proxy_sha256:
                emit_pipeline_event("CHECKPOINT_REJECTED", job_id=job_id, block_id=cp.block_id, events_sink=events_sink, reason="proxy_sha256_mismatch")
                return False
            if expected_params_fingerprint:
                if not cp.params_fingerprint:
                    if not allow_legacy_empty_fingerprint:
                        emit_pipeline_event(
                            "CHECKPOINT_REJECTED",
                            job_id=job_id,
                            block_id=cp.block_id,
                            events_sink=events_sink,
                            reason="params_fingerprint_missing",
                        )
                        return False
                elif cp.params_fingerprint != expected_params_fingerprint:
                    emit_pipeline_event(
                        "CHECKPOINT_REJECTED",
                        job_id=job_id,
                        block_id=cp.block_id,
                        events_sink=events_sink,
                        reason="params_mismatch",
                    )
                    return False
            if cp.validation_status != "VALID":
                emit_pipeline_event("CHECKPOINT_REJECTED", job_id=job_id, block_id=cp.block_id, events_sink=events_sink, reason=f"status={cp.validation_status}")
                return False
            ok, err = self.validate_gemini_block_payload(cp.result_json)
            if not ok:
                emit_pipeline_event("CHECKPOINT_REJECTED", job_id=job_id, block_id=cp.block_id, events_sink=events_sink, reason=err)
                return False
            return True

        auth_keys_by_block: dict[int, CheckpointReference] = {}
        rejected_authoritative_keys: set[str] = set()
        if self.state_repository is not None:
            for ref in self.state_repository.list_checkpoint_references(job_id):
                auth_keys_by_block[ref.block_index] = ref
                if ref.size_bytes > 0:
                    head = self.storage.head_object(ref.object_key)
                    if head is None or head.size_bytes != ref.size_bytes:
                        rejected_authoritative_keys.add(ref.object_key)
                        emit_pipeline_event(
                            "CHECKPOINT_REJECTED",
                            job_id=job_id,
                            block_id=ref.block_id,
                            events_sink=events_sink,
                            reason="size_mismatch",
                        )
                        continue
                if ref.sha256:
                    if not self.storage.verify_object_sha256_streaming(ref.object_key, ref.sha256):
                        rejected_authoritative_keys.add(ref.object_key)
                        emit_pipeline_event(
                            "CHECKPOINT_REJECTED",
                            job_id=job_id,
                            block_id=ref.block_id,
                            events_sink=events_sink,
                            reason="sha256_mismatch",
                        )
                        continue
                try:
                    raw = self.storage.get_json(ref.object_key)
                    if raw is None:
                        rejected_authoritative_keys.add(ref.object_key)
                        emit_pipeline_event(
                            "CHECKPOINT_REJECTED",
                            job_id=job_id,
                            block_id=ref.block_id,
                            events_sink=events_sink,
                            reason="authoritative_object_missing",
                        )
                        continue
                    cp = BlockCheckpoint.model_validate(raw)
                except (CorruptStoredObjectError, ValidationError) as exc:
                    rejected_authoritative_keys.add(ref.object_key)
                    emit_pipeline_event(
                        "CHECKPOINT_REJECTED",
                        job_id=job_id,
                        block_id=ref.block_id,
                        events_sink=events_sink,
                        reason=f"corrupt:{type(exc).__name__}",
                    )
                    continue
                if cp.fencing_token != ref.fencing_token:
                    rejected_authoritative_keys.add(ref.object_key)
                    emit_pipeline_event(
                        "CHECKPOINT_REJECTED",
                        job_id=job_id,
                        block_id=cp.block_id,
                        events_sink=events_sink,
                        reason="fencing_token_mismatch",
                    )
                    continue
                if _validate_cp(cp, key=ref.object_key):
                    emit_pipeline_event("CHECKPOINT_FOUND", job_id=job_id, block_id=cp.block_id, events_sink=events_sink, block_index=cp.block_index)
                    valid_blocks[cp.block_index] = cp
                else:
                    rejected_authoritative_keys.add(ref.object_key)

        prefix = f"jobs/{job_id}/blocks/"
        for key in self.storage.list_keys(prefix):
            if not key.endswith(".json") or key in rejected_authoritative_keys:
                continue
            try:
                raw = self.storage.get_json(key)
                if raw is None:
                    continue
                cp = BlockCheckpoint.model_validate(raw)
            except (CorruptStoredObjectError, ValidationError) as exc:
                emit_pipeline_event(
                    "CHECKPOINT_REJECTED",
                    job_id=job_id,
                    events_sink=events_sink,
                    key=key,
                    reason=f"corrupt:{type(exc).__name__}",
                )
                continue
            if cp.block_index in valid_blocks:
                continue
            # Si hay StateRepository, cualquier archivo físico con fencing_token > 0 que NO fue
            # registrado autoritativamente es un objeto huérfano (worker antiguo) y se rechaza.
            if self.state_repository is not None and cp.fencing_token > 0:
                ref = auth_keys_by_block.get(cp.block_index)
                if ref is None or ref.object_key != key or ref.fencing_token != cp.fencing_token:
                    emit_pipeline_event(
                        "CHECKPOINT_REJECTED",
                        job_id=job_id,
                        block_id=cp.block_id,
                        events_sink=events_sink,
                        reason="orphan_unregistered_checkpoint",
                    )
                    continue
            if not _validate_cp(cp, key=key):
                continue
            emit_pipeline_event("CHECKPOINT_FOUND", job_id=job_id, block_id=cp.block_id, events_sink=events_sink, block_index=cp.block_index)
            prev = valid_blocks.get(cp.block_index)
            if prev is None or cp.completed_at >= prev.completed_at:
                valid_blocks[cp.block_index] = cp
        return valid_blocks

    def commit_block_result(
        self,
        *,
        job: DurableJobRecord,
        spec: BlockSpec,
        model_used: str,
        result_json: dict[str, Any],
        params_fingerprint: str = "",
        worker_id: str | None = None,
        require_job_lease: bool = False,
        lease_id: str | None = None,
        fencing_token: int = 0,
        now_ts: float | None = None,
        events_sink: list[dict[str, Any]] | None = None,
    ) -> BlockCheckpoint:
        """Ejecuta los pasos 2 -> 3 -> 4 -> 5 -> 6 de la secuencia obligatoria de checkpoint."""
        # Paso 2: Validar respuesta
        ok, err = self.validate_gemini_block_payload(result_json)
        if not ok:
            raise ValueError(f"Respuesta de bloque {spec.block_index} inválida: {err}")

        block_id = self.build_block_id(
            job.job_id,
            job.proxy_sha256,
            spec.block_index,
            spec.start_sec,
            spec.end_sec,
        )
        # Verificar propiedad del lease y fencing_token antes de escribir
        if worker_id is not None:
            if require_job_lease and not self.is_job_lease_owner(
                job.job_id,
                worker_id,
                lease_id=lease_id,
                fencing_token=(fencing_token if fencing_token > 0 else None),
                now_ts=now_ts,
            ):
                if self.lease_coordinator is not None and fencing_token > 0:
                    cur_ft = self.lease_coordinator.current_fencing_token(job.job_id)
                    if cur_ft != fencing_token:
                        raise FencingTokenMismatchError(
                            f"Worker '{worker_id}' tiene fencing_token obsoleto ({fencing_token} != {cur_ft}) "
                            f"para trabajo '{job.job_id}' antes de confirmar bloque {spec.block_index}."
                        )
                raise LeaseLostError(
                    f"Worker '{worker_id}' perdió el job lease de '{job.job_id}' antes de confirmar bloque {spec.block_index}."
                )
            if block_id in self._active_leases and not self.is_block_lease_owner(block_id, worker_id):
                raise LeaseLostError(
                    f"Worker '{worker_id}' perdió el block lease de '{block_id}' antes de confirmar."
                )

        eff_ft = max(0, int(fencing_token))
        cp = BlockCheckpoint(
            block_id=block_id,
            job_id=job.job_id,
            work_id=job.work_id,
            proxy_sha256=job.proxy_sha256,
            params_fingerprint=params_fingerprint,
            block_index=spec.block_index,
            start_sec=spec.start_sec,
            end_sec=spec.end_sec,
            model_used=model_used,
            validation_status="VALID",
            result_json=result_json,
            completed_at=time.time(),
            error=None,
            fencing_token=eff_ft,
        )
        key = self.block_object_key(job.job_id, block_id, fencing_token=eff_ft)

        # Paso 3: Guardar resultado físico inmutable por generación en almacenamiento durable
        obj_meta = self.storage.put_json(key, cp.model_dump(mode="json"))

        # Paso 4: Verificar que el objeto existe y puede leerse con integridad
        if not self.storage.exists(key):
            raise RuntimeError(f"Verificación fallida: el checkpoint {key} no existe tras guardar.")
        verified_raw = self.storage.get_json(key)
        if verified_raw is None:
            raise RuntimeError(f"Verificación fallida: no se pudo releer el checkpoint {key}.")
        verified_cp = BlockCheckpoint.model_validate(verified_raw)
        if verified_cp.block_id != block_id or verified_cp.proxy_sha256 != job.proxy_sha256:
            raise RuntimeError(f"Verificación fallida: mismatch de identidad en {key}.")

        # Paso 5: Confirmación autoritativa en StateRepository (rechaza workers antiguos / cancelados)
        if self.state_repository is not None and eff_ft > 0:
            ref = CheckpointReference(
                block_id=block_id,
                job_id=job.job_id,
                work_id=job.work_id,
                block_index=spec.block_index,
                object_key=key,
                fencing_token=eff_ft,
                params_fingerprint=params_fingerprint,
                proxy_sha256=job.proxy_sha256,
                sha256=obj_meta.sha256,
                size_bytes=obj_meta.size_bytes,
                committed_at=verified_cp.completed_at,
            )
            self.state_repository.commit_checkpoint_reference(
                ref,
                worker_id=worker_id,
                lease_id=lease_id,
                now_ts=now_ts,
            )

        # Paso 6: Solo tras confirmación autoritativa, persistir BLOCK_COMPLETED
        valid_count = len(self.load_valid_completed_blocks(job.job_id, job.proxy_sha256, params_fingerprint))
        total = max(job.total_blocks, valid_count)
        pct = int(20 + (valid_count / max(1, total)) * 65)
        if self.state_repository is not None and eff_ft > 0:
            self.state_repository.update_job_state(
                job.job_id,
                DurableJobState.BLOCK_COMPLETED,
                fencing_token=eff_ft,
                worker_id=worker_id,
                lease_id=lease_id,
                now_ts=now_ts,
                completed_blocks=valid_count,
                total_blocks=total,
                progress_percent=pct,
                progress_message=f"Bloque {spec.block_index + 1} de {total} verificado y guardado.",
                clear_error=True,
                events_sink=events_sink,
            )
        else:
            self.job_store.transition_state(
                job.job_id,
                DurableJobState.BLOCK_COMPLETED,
                completed_blocks=valid_count,
                total_blocks=total,
                progress_percent=pct,
                progress_message=f"Bloque {spec.block_index + 1} de {total} verificado y guardado.",
                clear_error=True,
                events_sink=events_sink,
            )
        emit_pipeline_event(
            "BLOCK_COMPLETED",
            job_id=job.job_id,
            block_id=block_id,
            events_sink=events_sink,
            block_index=spec.block_index,
            completed_blocks=valid_count,
            total_blocks=total,
            fencing_token=eff_ft,
        )
        return verified_cp

    def record_block_failure(
        self,
        *,
        job: DurableJobRecord,
        spec: BlockSpec,
        model_used: str,
        error_message: str,
        params_fingerprint: str = "",
        fencing_token: int | None = None,
        worker_id: str | None = None,
        lease_id: str | None = None,
        now_ts: float | None = None,
    ) -> BlockCheckpoint:
        """Registra un error de bloque sin borrar bloques previamente completados y marca RECOVERABLE."""
        block_id = self.build_block_id(
            job.job_id,
            job.proxy_sha256,
            spec.block_index,
            spec.start_sec,
            spec.end_sec,
        )
        eff_ft = max(0, int(fencing_token or 0))
        cp = BlockCheckpoint(
            block_id=block_id,
            job_id=job.job_id,
            work_id=job.work_id,
            proxy_sha256=job.proxy_sha256,
            params_fingerprint=params_fingerprint,
            block_index=spec.block_index,
            start_sec=spec.start_sec,
            end_sec=spec.end_sec,
            model_used=model_used,
            validation_status="FAILED",
            result_json={},
            completed_at=time.time(),
            error=error_message[:300],
            fencing_token=eff_ft,
        )
        if self.state_repository is not None and eff_ft > 0:
            # Si perdimos el lease/fencing_token, no sobrescribir estado de otro worker
            self.state_repository.mark_job_recoverable(
                job.job_id,
                fencing_token=eff_ft,
                worker_id=worker_id,
                lease_id=lease_id,
                now_ts=now_ts,
                error_report={"code": "block_failed", "block_index": spec.block_index, "detail": error_message[:300]},
                progress_message=f"Bloque {spec.block_index + 1} interrumpido; checkpoints previos conservados.",
            )
            self.storage.put_json(self.block_object_key(job.job_id, block_id, fencing_token=eff_ft), cp.model_dump(mode="json"))
            return cp
        self.storage.put_json(self.block_object_key(job.job_id, block_id), cp.model_dump(mode="json"))
        self.job_store.transition_state(
            job.job_id,
            DurableJobState.RECOVERABLE,
            error_report={"code": "block_failed", "block_index": spec.block_index, "detail": error_message[:300]},
            progress_message=f"Bloque {spec.block_index + 1} interrumpido; checkpoints previos conservados.",
        )
        return cp

    def run_or_resume_job(
        self,
        *,
        job_id: str,
        planned_blocks: list[BlockSpec],
        block_runner: Callable[[DurableJobRecord, BlockSpec], tuple[str, dict[str, Any]]],
        manifest_builder: Callable[[DurableJobRecord, list[BlockCheckpoint]], dict[str, Any]],
        worker_id: str = "worker-1",
    ) -> RecoveryRunResult:
        """Ejecuta o reanuda un trabajo procesando EXCLUSIVAMENTE los bloques pendientes."""
        job = self.job_store.get_job(job_id)
        if job is None:
            raise KeyError(f"Trabajo '{job_id}' no encontrado.")

        # Idempotencia: si ya está completado y el manifest existe, no volver a ejecutar Gemini
        if job.state == DurableJobState.COMPLETED and job.manifest_key and self.storage.exists(job.manifest_key):
            existing_blocks = self.load_valid_completed_blocks(job_id, job.proxy_sha256)
            return RecoveryRunResult(
                job_id=job_id,
                final_state=DurableJobState.COMPLETED,
                reused_blocks=sorted(existing_blocks.keys()),
                executed_blocks=[],
                manifest_key=job.manifest_key,
            )

        # Validar integridad del proxy almacenado antes de procesar
        if job.proxy_key and not self.job_store.verify_stored_proxy(job):
            self.job_store.transition_state(
                job_id,
                DurableJobState.FAILED,
                error_report={"code": "proxy_hash_mismatch", "detail": "El hash SHA-256 del proxy almacenado no coincide."},
                progress_message="Error de integridad en el proxy almacenado.",
            )
            return RecoveryRunResult(
                job_id=job_id,
                final_state=DurableJobState.FAILED,
                error="proxy_hash_mismatch",
            )

        job = self.job_store.transition_state(
            job_id,
            DurableJobState.ANALYZING,
            total_blocks=len(planned_blocks),
            progress_message="Analizando bloques pendientes...",
        )

        valid_blocks = self.load_valid_completed_blocks(job_id, job.proxy_sha256)
        reused: list[int] = []
        executed: list[int] = []
        failed: list[int] = []

        for spec in planned_blocks:
            if spec.block_index in valid_blocks:
                reused.append(spec.block_index)
                continue

            block_id = self.build_block_id(job.job_id, job.proxy_sha256, spec.block_index, spec.start_sec, spec.end_sec)
            if not self.acquire_block_lease(block_id, worker_id):
                # Otro worker ya está procesando este bloque
                continue
            try:
                # Re-verificar tras adquirir lease por si el otro worker lo completó justo antes
                refreshed = self.load_valid_completed_blocks(job_id, job.proxy_sha256)
                if spec.block_index in refreshed:
                    valid_blocks[spec.block_index] = refreshed[spec.block_index]
                    reused.append(spec.block_index)
                    continue

                model_used, payload = block_runner(job, spec)
                cp = self.commit_block_result(job=job, spec=spec, model_used=model_used, result_json=payload)
                valid_blocks[spec.block_index] = cp
                executed.append(spec.block_index)
                job = self.job_store.get_job(job_id) or job
            except Exception as exc:
                failed.append(spec.block_index)
                self.record_block_failure(job=job, spec=spec, model_used="", error_message=str(exc))
                return RecoveryRunResult(
                    job_id=job_id,
                    final_state=DurableJobState.RECOVERABLE,
                    reused_blocks=reused,
                    executed_blocks=executed,
                    failed_blocks=failed,
                    error=str(exc),
                )
            finally:
                self.release_block_lease(block_id, worker_id)

        # Verificar que todos los bloques planeados están completos antes de generar manifest
        if len(valid_blocks) < len(planned_blocks):
            return RecoveryRunResult(
                job_id=job_id,
                final_state=DurableJobState.ANALYZING,
                reused_blocks=reused,
                executed_blocks=executed,
            )

        ordered_cps = [valid_blocks[b.block_index] for b in planned_blocks]
        self.job_store.transition_state(
            job_id,
            DurableJobState.GENERATING_MANIFEST,
            progress_percent=92,
            progress_message="Generando manifest.json desde checkpoints verificados...",
        )
        manifest_payload = manifest_builder(job, ordered_cps)
        manifest_key = self.job_store.manifest_object_key(job.work_id)
        self.storage.put_json(manifest_key, manifest_payload)
        if not self.storage.exists(manifest_key) or self.storage.get_json(manifest_key) is None:
            raise RuntimeError("No se pudo verificar el manifest.json guardado en almacenamiento durable.")

        self.job_store.transition_state(
            job_id,
            DurableJobState.COMPLETED,
            manifest_key=manifest_key,
            completed_blocks=len(ordered_cps),
            progress_percent=100,
            progress_message="Guion y manifest.json completados y persistidos.",
            clear_error=True,
        )
        return RecoveryRunResult(
            job_id=job_id,
            final_state=DurableJobState.COMPLETED,
            reused_blocks=reused,
            executed_blocks=executed,
            manifest_key=manifest_key,
        )
