"""Backend seguro (FastAPI) con credenciales verificables/revocables, rate-limit por IP+identidad, validación multimedia y caché R2."""

from __future__ import annotations

import asyncio
import collections
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from src.catalog_store import get_public_catalog, publish_youtube_catalog_entry
from src.checkpoint_manager import GeminiCheckpointManager, LeaseLostError
from src.cloud_cache import restore_manifest_from_r2, sync_manifest_to_r2
from src.durable_storage import (
    CorruptStoredObjectError,
    DurableJobRecord,
    DurableJobState,
    DurableJobStore,
    INTERRUPTED_ACTIVE_STATES,
    IncompatibleSchemaVersionError,
    LocalSimulatedObjectStorage,
    ObjectStorageAdapter,
    OptimisticLockError,
    emit_pipeline_event,
)
from src.r2_storage_adapter import create_object_storage_adapter
from src.lease_coordinator import (
    FencingTokenMismatchError,
    LeaseCoordinator,
    LeaseError,
    LeaseExpiredError,
    LeaseHeartbeat,
    SqliteLeaseCoordinator,
)
from src.state_repository import (
    InvalidStateTransitionError,
    LocalStateRepository,
    StateRepository,
    StateRepositoryUnavailableError,
)
from src.postgres_lease_coordinator import create_lease_coordinator
from src.postgres_state_repository import create_state_repository
from src.title_identification import GroundingProvider, HomologousTitleIdentifier
from src.gemini_quota import (
    GeminiQuotaLimitError,
    check_gemini_quota_before_call,
    expire_stale_gemini_reservations,
    get_daily_gemini_usage,
    set_quota_state_repository,
)
from src.google_tts_engine import get_monthly_google_usage
from src.media_validator import validate_upload_metadata, validate_uploaded_file_signature
from src.mem_diag import log_memory_snapshot
from src.overlay_exporter import extract_youtube_video_id
from src.pot_provider import check_pot_provider_health
from src.state_store import (
    create_client_credential,
    get_client_credential,
    get_job_record,
    get_package_owner,
    get_state_db_path,
    mark_interrupted_jobs_on_startup,
    register_package_owner,
    revoke_client_credential,
    touch_client_last_seen,
    upsert_job_record,
)

PROJECT_ROOT = Path(__file__).resolve().parent
CACHE_ROOT = PROJECT_ROOT / "cache_overlays" / "youtube"
JOBS_WORK_ROOT = PROJECT_ROOT / "work" / "server_jobs"
DURABLE_SIM_ROOT = Path(os.getenv("SONORA_DURABLE_STORE_DIR") or str(PROJECT_ROOT / "durable_store_sim"))
CACHE_ROOT.mkdir(parents=True, exist_ok=True)
JOBS_WORK_ROOT.mkdir(parents=True, exist_ok=True)
_DURABLE_STORAGE: ObjectStorageAdapter = create_object_storage_adapter(local_root=DURABLE_SIM_ROOT)
_DURABLE_JOB_STORE = DurableJobStore(_DURABLE_STORAGE)
_LEASE_COORDINATOR, _LEASE_BACKEND = create_lease_coordinator(db_path_provider=get_state_db_path)
_STATE_REPOSITORY, _STATE_BACKEND = create_state_repository(
    job_store=_DURABLE_JOB_STORE,
    lease_coordinator=_LEASE_COORDINATOR,
    db_path_provider=get_state_db_path,
)
if _STATE_BACKEND == "postgres":
    set_quota_state_repository(_STATE_REPOSITORY)
_CHECKPOINT_MANAGER = GeminiCheckpointManager(
    _DURABLE_STORAGE,
    _DURABLE_JOB_STORE,
    state_repository=_STATE_REPOSITORY,
    lease_coordinator=_LEASE_COORDINATOR,
)
_TITLE_IDENTIFIER = HomologousTitleIdentifier(_DURABLE_STORAGE, grounding_provider=None)


def _effective_state_repository(
    *,
    job_store: DurableJobStore | None = None,
    checkpoint_manager: GeminiCheckpointManager | None = None,
    state_repository: StateRepository | None = None,
    lease_coordinator: LeaseCoordinator | None = None,
) -> StateRepository:
    """Resuelve la instancia compartida de `StateRepository` evitando duplicar BD ni romper pruebas heredadas."""
    if state_repository is not None:
        return state_repository
    if checkpoint_manager is not None and checkpoint_manager.state_repository is not None:
        return checkpoint_manager.state_repository
    if _STATE_BACKEND == "postgres" and job_store is None:
        return _STATE_REPOSITORY
    target_js = job_store or _DURABLE_JOB_STORE
    if isinstance(_STATE_REPOSITORY, LocalStateRepository) and _STATE_REPOSITORY.job_store is target_js:
        return _STATE_REPOSITORY
    if _STATE_BACKEND == "postgres":
        return _STATE_REPOSITORY
    eff_lc = lease_coordinator or (
        checkpoint_manager.lease_coordinator if checkpoint_manager is not None and checkpoint_manager.lease_coordinator is not None else _LEASE_COORDINATOR
    )
    return LocalStateRepository(target_js, eff_lc, db_path_provider=get_state_db_path)


def _persist_proxy_to_storage_and_repo(
    storage: ObjectStorageAdapter,
    repo: StateRepository,
    job_id: str,
    local_file: Path,
    *,
    expected_sha256: str | None = None,
    events_sink: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Persiste el proxy por streaming en `ObjectStorageAdapter` y actualiza estado `UPLOADED` en `StateRepository`."""
    if isinstance(repo, LocalStateRepository):
        return repo.job_store.save_proxy_from_file(
            job_id,
            local_file,
            expected_sha256=expected_sha256,
            events_sink=events_sink,
        )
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

    key = DurableJobStore.proxy_object_key(job_id, sha)
    meta = storage.put_file_streaming(key, src, content_type="video/mp4")
    if meta.sha256 != sha:
        storage.delete(key)
        raise RuntimeError(f"SHA-256 inconsistente durante persistencia streaming del proxy para {job_id}.")
    if not storage.exists(key) or not storage.verify_object_sha256_streaming(key, sha):
        storage.delete(key)
        raise RuntimeError(f"Verificación posterior a escritura fallida para el proxy de {job_id}.")
    repo.update_job_state(
        job_id,
        DurableJobState.UPLOADED,
        proxy_sha256=sha,
        proxy_key=key,
        progress_percent=15,
        progress_message="Proxy persistido y verificado en almacenamiento durable.",
        events_sink=events_sink,
    )
    return key, sha


def _verify_stored_proxy_via_storage(storage: ObjectStorageAdapter, rec: DurableJobRecord) -> bool:
    if not rec.proxy_key or not rec.proxy_sha256:
        return False
    if not storage.exists(rec.proxy_key):
        return False
    return storage.verify_object_sha256_streaming(rec.proxy_key, rec.proxy_sha256)

# Hooks exclusivos para pruebas locales de integración (en producción permanecen en None)
_LOCAL_CHUNK_EXECUTOR_OVERRIDE: Any | None = None
_LOCAL_POLISH_EXECUTOR_OVERRIDE: Any | None = None
_LOCAL_DURATION_OVERRIDE: float | None = None


def _build_params_fingerprint_for_job(rec: DurableJobRecord) -> str:
    params = rec.processing_params or {}
    return GeminiCheckpointManager.build_params_fingerprint(
        mode=rec.mode,
        extended_ad=bool(params.get("extended_ad", False)),
        analysis_fps=float(params.get("analysis_fps", 1.0)),
        general_video=bool(params.get("general", True)),
    )


def _has_valid_polished_script(
    storage: ObjectStorageAdapter,
    rec: DurableJobRecord,
    *,
    checkpoint_manager: GeminiCheckpointManager | None = None,
    events_sink: list[dict[str, Any]] | None = None,
) -> bool:
    """Indica si el guion pulido es-MX ya está guardado y verificado en almacenamiento durable."""
    cm = checkpoint_manager or GeminiCheckpointManager(storage, _DURABLE_JOB_STORE)
    params_fp = _build_params_fingerprint_for_job(rec)
    return (
        cm.load_valid_script_artifact(
            rec.job_id,
            "polished",
            rec.proxy_sha256,
            params_fp,
            events_sink=events_sink,
        )
        is not None
    )
_LOCAL_EVENTS_SINK: list[dict[str, Any]] | None = None
_ENQUEUED_DURABLE_JOBS: set[str] = set()


def _strip_proxy_suffix_from_filename(filename: str) -> str:
    """Elimina el sufijo técnico `_proxy_480p` añadido por Android al nombre enviado para identificación."""
    raw = (filename or "").strip()
    if not raw:
        return "video_local.mp4"
    p = Path(raw)
    clean_stem = re.sub(r"(?i)[._-]?proxy(?:[._-]?480p)?$", "", p.stem).strip(" _.-") or p.stem
    return f"{clean_stem}{p.suffix}" if p.suffix else clean_stem


def _align_script_for_device_tts(script: Any, mode: str, local_proxy_path: Path) -> Any:
    """Aplica limpieza es-MX, Silero VAD (si disponible) y resolución de solapamientos igual que main.py."""
    from src.analyzer import EpisodeScript, Segment
    from src.tts import _clean_spanish_text, _resolve_overlaps

    vad_intervals: list[tuple[float, float]] | None = None
    # Only AD uses speech masks. BOTH already schedules the dubbed dialogue.
    if mode == "ad":
        try:
            from src.local_audio import detect_speech_intervals_vad
            vad_intervals = detect_speech_intervals_vad(local_proxy_path)
        except Exception as exc:
            print(f"[alignment] using script masks: {type(exc).__name__}", flush=True)

    virtual_clips: list[dict[str, Any]] = []
    forbidden_dialogues: list[tuple[float, float]] = []
    for seg in getattr(script, "segments", []) or []:
        if mode == "ad" and seg.type == "dialogue":
            forbidden_dialogues.append((max(0.0, seg.start_sec), max(seg.start_sec + 0.2, seg.end_sec)))
            continue
        cleaned = _clean_spanish_text(seg.text or "")
        if not cleaned:
            continue
        words = max(1, len(cleaned.split()))
        est_dur = max(0.8, round(words / 2.7, 2))
        virtual_clips.append(
            {
                "type": seg.type,
                "start_sec": max(0.0, float(seg.start_sec)),
                "end_sec": max(float(seg.start_sec) + est_dur, float(seg.end_sec)),
                "duration_sec": est_dur,
                "speaker_id": seg.speaker_id,
                "character_name": seg.character_name,
                "voice_profile": seg.voice_profile,
                "emotion": getattr(seg, "emotion", "neutral"),
                "is_thought": bool(getattr(seg, "is_thought", False)),
                "text": cleaned,
            }
        )

    if not virtual_clips:
        return script

    extra_forbidden = vad_intervals if (mode == "ad" and vad_intervals) else forbidden_dialogues
    aligned_clips = _resolve_overlaps(
        virtual_clips,
        extra_forbidden_intervals=extra_forbidden,
        retempo_files=False,
    )
    aligned_segments = [
        Segment(
            type=c["type"],
            start_sec=c["start_sec"],
            end_sec=round(c["start_sec"] + c["duration_sec"], 2),
            speaker_id=c["speaker_id"],
            character_name=c["character_name"],
            voice_profile=c["voice_profile"],
            emotion=c["emotion"],
            is_thought=c["is_thought"],
            text=c["text"],
        )
        for c in aligned_clips
    ]
    return EpisodeScript(summary=getattr(script, "summary", ""), segments=aligned_segments)


def execute_durable_local_pipeline(
    job_id: str,
    *,
    storage: ObjectStorageAdapter | None = None,
    job_store: DurableJobStore | None = None,
    checkpoint_manager: GeminiCheckpointManager | None = None,
    state_repository: StateRepository | None = None,
    lease_coordinator: LeaseCoordinator | None = None,
    title_identifier: HomologousTitleIdentifier | None = None,
    chunk_executor: Any | None = None,
    polish_executor: Any | None = None,
    duration_override: float | None = None,
    chunk_sec: float = 240.0,
    worker_id: str = "worker-local",
    events_sink: list[dict[str, Any]] | None = None,
    target_overlay_root: Path | None = None,
    cancel_check: Any | None = None,
    on_progress: Any | None = None,
    byok_key: str | None = None,
    daily_token_limit: int | None = None,
    apply_device_alignment: bool = True,
    lease_ttl_sec: float = LeaseHeartbeat.DEFAULT_TTL_SEC,
    heartbeat_interval_sec: float = LeaseHeartbeat.DEFAULT_INTERVAL_SEC,
    clock: Any | None = None,
    before_manifest_commit_hook: Any | None = None,
) -> DurableJobRecord:
    """Ejecuta o reanuda un trabajo local completo conectado a StateRepository, LeaseCoordinator,
    GeminiCheckpointManager, HomologousTitleIdentifier y export_overlay_package (Fase 3.5C)."""
    from src.analyzer import JobCancelledError, analyze_video_chunked
    from src.media import get_media_duration
    from src.overlay_exporter import export_overlay_package

    st = storage or _DURABLE_STORAGE
    js = job_store or _DURABLE_JOB_STORE
    repo = _effective_state_repository(
        job_store=js,
        checkpoint_manager=checkpoint_manager,
        state_repository=state_repository,
        lease_coordinator=lease_coordinator,
    )
    lc: LeaseCoordinator = lease_coordinator or getattr(repo, "leases", None) or _LEASE_COORDINATOR
    if checkpoint_manager is not None:
        cm = checkpoint_manager
        if cm.state_repository is None:
            cm.state_repository = repo
        if cm.lease_coordinator is None:
            cm.lease_coordinator = lc
    else:
        cm = _CHECKPOINT_MANAGER
        if cm.state_repository is not repo or cm.lease_coordinator is not lc:
            cm = GeminiCheckpointManager(st, js, state_repository=repo, lease_coordinator=lc)
    ti = title_identifier or _TITLE_IDENTIFIER

    def _cur_now() -> float | None:
        return float(clock()) if clock is not None else None

    rec = repo.get_job(job_id)
    if rec is None:
        raise KeyError(f"Trabajo '{job_id}' no encontrado en almacenamiento durable.")

    # Trabajo ya completado con manifest válido -> idempotente, 0 llamadas extra
    if rec.state == DurableJobState.COMPLETED and rec.manifest_key and st.exists(rec.manifest_key):
        return rec
    if rec.state == DurableJobState.CANCELLED:
        return rec

    eff_ttl = max(0.05, float(lease_ttl_sec if lease_ttl_sec is not None else LeaseHeartbeat.DEFAULT_TTL_SEC))
    acq = repo.acquire_job_lease(job_id, worker_id, ttl_sec=eff_ttl, now_ts=_cur_now())
    if not acq.acquired or acq.lease is None:
        raise RuntimeError(
            f"Trabajo '{job_id}' ya está siendo ejecutado o recuperado por otro worker ({acq.rejection_reason})."
        )
    lease = acq.lease
    heartbeat = LeaseHeartbeat(
        lc,
        lease,
        ttl_sec=eff_ttl,
        interval_sec=max(0.01, float(heartbeat_interval_sec)),
        clock=clock,
    )
    # Solo iniciar hilo en segundo plano si no hay reloj determinista inyectado
    if clock is None:
        heartbeat.start()

    is_recovery = rec.state == DurableJobState.RECOVERABLE or rec.completed_blocks > 0
    if is_recovery:
        emit_pipeline_event(
            "RECOVERY_STARTED",
            job_id=job_id,
            events_sink=events_sink,
            previous_state=rec.state.value,
            fencing_token=lease.fencing_token,
        )

    temp_work_dir = JOBS_WORK_ROOT / f"durable_run_{job_id}_{worker_id}"
    eff_byok_key = (byok_key or "").strip() or None
    eff_quota_scope = _quota_scope_for_key(eff_byok_key)
    try:
        log_memory_snapshot("durable_job_start", job_id=job_id, extra={"recovery": is_recovery, "mode": rec.mode})
        heartbeat.ensure_valid(now_ts=_cur_now())
        if cancel_check is not None and cancel_check():
            raise JobCancelledError("Trabajo cancelado por el usuario antes de iniciar.")

        # 1. Verificar existencia e integridad SHA-256 del proxy almacenado (streaming sin cargar todo en RAM)
        params_fp = _build_params_fingerprint_for_job(rec)
        has_polished_without_proxy = (
            rec.mode != "ad"
            and cm.load_valid_script_artifact(
                rec.job_id,
                "polished",
                rec.proxy_sha256,
                params_fp,
                events_sink=events_sink,
            )
            is not None
        )
        proxy_exists = bool(rec.proxy_key and st.exists(rec.proxy_key))
        temp_work_dir.mkdir(parents=True, exist_ok=True)
        local_proxy_path = temp_work_dir / (rec.original_filename or f"{rec.work_id}.mp4")

        if not proxy_exists:
            if not has_polished_without_proxy:
                return repo.mark_job_failed(
                    job_id,
                    fencing_token=lease.fencing_token,
                    worker_id=worker_id,
                    lease_id=lease.lease_id,
                    now_ts=_cur_now(),
                    error_report={"code": "proxy_missing", "detail": "El archivo proxy no existe en almacenamiento durable."},
                    progress_message="Proxy ausente; no se puede recuperar el trabajo.",
                    events_sink=events_sink,
                )
        else:
            if not st.verify_object_sha256_streaming(rec.proxy_key, rec.proxy_sha256):
                return repo.mark_job_failed(
                    job_id,
                    fencing_token=lease.fencing_token,
                    worker_id=worker_id,
                    lease_id=lease.lease_id,
                    now_ts=_cur_now(),
                    error_report={"code": "proxy_hash_mismatch", "detail": "El SHA-256 del proxy almacenado no coincide."},
                    progress_message="Error de integridad en el proxy almacenado.",
                    events_sink=events_sink,
                )

            emit_pipeline_event("PROXY_VERIFIED", job_id=job_id, events_sink=events_sink, proxy_sha256=rec.proxy_sha256[:16])

            # 2. Materializar proxy en directorio temporal por bloques (se borra al terminar)
            if not st.copy_to_file_streaming(rec.proxy_key, local_proxy_path):
                if not has_polished_without_proxy:
                    return repo.mark_job_failed(
                        job_id,
                        fencing_token=lease.fencing_token,
                        worker_id=worker_id,
                        lease_id=lease.lease_id,
                        now_ts=_cur_now(),
                        error_report={"code": "proxy_missing", "detail": "No se pudo materializar el proxy desde almacenamiento durable."},
                        progress_message="Error al preparar proxy para procesamiento.",
                        events_sink=events_sink,
                    )

        # 3. Identificación homologada (separada del análisis de escenas, cacheada por proxy_sha256)
        ident_dict = rec.identification
        if ident_dict is None:
            clean_ident_name = _strip_proxy_suffix_from_filename(rec.original_filename or local_proxy_path.name)
            ident_meta = ti.identify(
                identity_key=rec.proxy_sha256 or rec.work_id,
                original_filename=clean_ident_name,
                duration_sec=duration_override,
                job_id=job_id,
                events_sink=events_sink,
            )
            ident_dict = ident_meta.model_dump(mode="json")
            rec = repo.update_job_state(
                job_id,
                rec.state,
                fencing_token=lease.fencing_token,
                worker_id=worker_id,
                lease_id=lease.lease_id,
                now_ts=_cur_now(),
                identification=ident_dict,
                identification_key=ti.cache_key(rec.proxy_sha256 or rec.work_id),
                events_sink=events_sink,
            )

        # 4. Ejecutar análisis por bloques envuelto en GeminiCheckpointManager + StateRepository + FencingToken
        params = rec.processing_params or {}
        script_out_path = temp_work_dir / f"{rec.work_id}_script.json"
        full_script = analyze_video_chunked(
            video_path=local_proxy_path,
            work_dir=temp_work_dir,
            output_json_path=script_out_path,
            chunk_sec=float(params.get("chunk_sec", chunk_sec)),
            mode=rec.mode,  # type: ignore[arg-type]
            general_video=bool(params.get("general", True)),
            analysis_fps=float(params.get("analysis_fps", 1.0)),
            checkpoint_manager=cm,
            durable_job=rec,
            state_repository=repo,
            lease_id=lease.lease_id,
            fencing_token=lease.fencing_token,
            lease_heartbeat=heartbeat,
            clock=clock,
            extended_ad=bool(params.get("extended_ad", False)),
            duration_override=duration_override,
            chunk_executor=chunk_executor,
            polish_executor=polish_executor,
            worker_id=worker_id,
            events_sink=events_sink,
            cancel_check=cancel_check,
            on_progress=on_progress,
            api_key=eff_byok_key,
            quota_scope=eff_quota_scope,
            daily_token_limit=daily_token_limit,
        )

        if cancel_check is not None and cancel_check():
            raise JobCancelledError("Trabajo cancelado por el usuario antes de exportar manifest.")

        # Verificar propiedad del lease y fencing_token antes de consolidar y confirmar manifest
        heartbeat.ensure_valid(now_ts=_cur_now())
        if not heartbeat.beat(now_ts=_cur_now()):
            heartbeat.ensure_valid(now_ts=_cur_now())

        # 4b. Alineación para TTS del dispositivo (limpieza es-MX + Silero VAD + _resolve_overlaps)
        if apply_device_alignment and full_script.segments:
            log_memory_snapshot("alignment_start", job_id=job_id, extra={"mode": rec.mode})
            full_script = _align_script_for_device_tts(full_script, rec.mode, local_proxy_path)
            log_memory_snapshot("alignment_done", job_id=job_id, extra={"mode": rec.mode})

        # 5. Consolidar y exportar manifest.json con metadatos de identificación (sin alterar video_id técnico)
        repo.update_job_state(
            job_id,
            DurableJobState.GENERATING_MANIFEST,
            fencing_token=lease.fencing_token,
            worker_id=worker_id,
            lease_id=lease.lease_id,
            now_ts=_cur_now(),
            progress_percent=95,
            progress_message="Generando manifest.json final...",
            events_sink=events_sink,
        )
        if on_progress is not None:
            on_progress(95, "Generando manifest.json final...", "")

        overlay_root = target_overlay_root or CACHE_ROOT
        overlay_dir = overlay_root / _safe_video_id(rec.work_id)
        display_title = (
            (ident_dict.get("canonical_title") if isinstance(ident_dict, dict) else None)
            or Path(_strip_proxy_suffix_from_filename(rec.original_filename or rec.work_id)).stem
        )
        if duration_override and duration_override > 0:
            eff_dur = float(duration_override)
        else:
            try:
                eff_dur = float(get_media_duration(local_proxy_path))
            except Exception:
                eff_dur = max(1.0, max((s.end_sec for s in full_script.segments), default=1.0))

        manifest_path = export_overlay_package(
            overlay_dir,
            raw_input=str(local_proxy_path),
            title=display_title,
            duration_sec=eff_dur,
            mode=rec.mode,
            script=full_script,
            voice_wavs={},
            clips_by_track={},
            video_id_override=rec.work_id,
            identification=ident_dict,
        )
        manifest_payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_key = js.manifest_object_key(rec.work_id)

        if before_manifest_commit_hook is not None:
            before_manifest_commit_hook(job_id, worker_id, lease)

        # Validación autoritativa de cancelación + fencing_token + lease justo antes de publicar manifest definitivo
        cur_before_commit = repo.get_job(job_id)
        if cur_before_commit is not None and cur_before_commit.state == DurableJobState.CANCELLED:
            raise JobCancelledError("Trabajo cancelado antes de publicar manifest definitivo.")
        heartbeat.ensure_valid(now_ts=_cur_now())

        st.put_json(manifest_key, manifest_payload)
        verified_manifest = st.get_json(manifest_key) if st.exists(manifest_key) else None
        if verified_manifest is None or verified_manifest.get("video_id") != rec.work_id:
            raise RuntimeError("No se pudo verificar manifest.json en almacenamiento durable.")
        emit_pipeline_event(
            "MANIFEST_COMMITTED",
            job_id=job_id,
            events_sink=events_sink,
            manifest_key=manifest_key,
            fencing_token=lease.fencing_token,
        )

        final_rec = repo.mark_job_completed(
            job_id,
            manifest_key=manifest_key,
            fencing_token=lease.fencing_token,
            worker_id=worker_id,
            lease_id=lease.lease_id,
            now_ts=_cur_now(),
            progress_message="Guion y manifest.json completados.",
            events_sink=events_sink,
        )
        # Eliminar proxy privado temporal SOLO tras confirmar COMPLETED (nunca en RECOVERABLE/CANCELLED)
        if rec.proxy_key:
            try:
                if st.exists(rec.proxy_key):
                    st.delete(rec.proxy_key)
                    emit_pipeline_event(
                        "TEMP_PROXY_DELETED",
                        job_id=job_id,
                        events_sink=events_sink,
                        proxy_key=rec.proxy_key,
                    )
            except Exception as del_exc:
                emit_pipeline_event(
                    "TEMP_PROXY_DELETE_FAILED",
                    job_id=job_id,
                    events_sink=events_sink,
                    proxy_key=rec.proxy_key,
                    error=type(del_exc).__name__,
                )
        if is_recovery:
            emit_pipeline_event("RECOVERY_COMPLETED", job_id=job_id, events_sink=events_sink, manifest_key=manifest_key)
        emit_pipeline_event("JOB_COMPLETED", job_id=job_id, events_sink=events_sink, manifest_key=manifest_key)
        return final_rec
    except JobCancelledError:
        try:
            cur = repo.get_job(job_id)
            if cur is not None and cur.state != DurableJobState.CANCELLED:
                repo.update_job_state(
                    job_id,
                    DurableJobState.CANCELLED,
                    progress_message="Trabajo cancelado por el usuario.",
                    events_sink=events_sink,
                )
        except (OptimisticLockError, InvalidStateTransitionError, LeaseError):
            pass
        emit_pipeline_event("JOB_CANCELLED", job_id=job_id, events_sink=events_sink)
        return repo.get_job(job_id) or rec
    except LeaseError:
        # Pérdida de lease / fencing token obsoleto: detenerse de forma controlada SIN marcar FAILED
        emit_pipeline_event(
            "LEASE_LOST",
            job_id=job_id,
            events_sink=events_sink,
            worker_id=worker_id,
            fencing_token=lease.fencing_token,
        )
        raise
    finally:
        # Libera el lease ÚNICAMENTE si seguimos siendo el propietario exacto (worker_id + lease_id + fencing_token)
        heartbeat.stop(release=True)
        shutil.rmtree(temp_work_dir, ignore_errors=True)
        log_memory_snapshot("durable_job_end", job_id=job_id)

_STARTUP_LOCK = threading.RLock()
_STARTUP_COMPLETED = False


def _staging_recovery_probe():
    import hashlib
    from src.analyzer import Segment
    storage, repo = _DURABLE_STORAGE, _STATE_REPOSITORY
    if (os.getenv("RENDER_SERVICE_ID") != "srv-dcrhko8m7kps739bq6mg"
            or _STATE_BACKEND != "postgres"
            or type(storage).__name__ != "R2ObjectStorageAdapter"
            or storage.config.bucket != "sonorad-ci-tests"):
        raise RuntimeError("probe isolation guard")
    jid = "probe36c4_8ab05e2"
    row = repo.get_job(jid)
    if row and row.state == DurableJobState.COMPLETED:
        assert storage.exists(row.manifest_key)
        print("PROBE36 manifest retained", flush=True)
        return

    def _make_proxy_bytes(tag: str) -> bytes:
        return b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + tag.encode("utf-8") + (b"A" * 4096)


    def _make_seg(start_sec: float, end_sec: float, text: str, seg_type: str = "ad") -> Segment:
        return Segment(
            type=seg_type,  # type: ignore[arg-type]
            start_sec=round(start_sec, 2),
            end_sec=round(end_sec, 2),
            speaker_id="AD" if seg_type == "ad" else "CHAR_01",
            character_name="Narrador AD" if seg_type == "ad" else "Koharu",
            voice_profile="narrator_ad" if seg_type == "ad" else "female_young",
            text=text,
        )



    if row is None:
        job_id = work_id = jid
        mode, owner_id = "both", "synthetic36c4"
        proxy_bytes = _make_proxy_bytes(job_id)
        psha = hashlib.sha256(proxy_bytes).hexdigest()
        pkey = DurableJobStore.proxy_object_key(job_id, psha)
        storage.put_bytes(pkey, proxy_bytes, content_type="video/mp4")
        repo.create_job(
            job_id=job_id,
            work_id=work_id,
            owner_id=owner_id,
            source_kind="local",
            mode=mode,
            original_filename=f"{job_id}.mp4",
            proxy_sha256=psha,
            processing_params={"mode": mode, "extended_ad": False, "general": True, "analysis_fps": 1.0},
        )
        repo.update_job_state(job_id, DurableJobState.UPLOADED, proxy_sha256=psha, proxy_key=pkey)
        phase = 1
    else:
        phase = 3 if storage.exists("probe36c4/8ab05e2/ready.json") else 2
    calls, polished, events = [], [], []
    def chunk(**kw):
        i = int(kw["chunk_tag"])
        if phase == 1 and i == 4:
            raise RuntimeError("probe-stop-1")
        calls.append(i)
        offset = float(kw["offset"])
        return ([_make_seg(offset+2, offset+6, f"Escena {i}")], [f"Resumen {i}"])
    def polish(**kw):
        polished.append(1)
        return kw["script"]
    def stop(*args):
        raise RuntimeError("probe-stop-2")
    try:
        final = execute_durable_local_pipeline(
            jid, chunk_executor=chunk, polish_executor=polish, events_sink=events,
            worker_id=f"probe36-{phase}", duration_override=1440 if phase < 3 else None,
            before_manifest_commit_hook=stop if phase == 2 else None)
    except RuntimeError as exc:
        if str(exc) != f"probe-stop-{phase}":
            raise
        if phase == 1:
            assert calls == [1,2,3] and not polished
        elif phase == 2:
            assert calls == [4,5,6] and len(polished) == 1
            assert any(e["event"] == "POLISHED_SCRIPT_SAVED" for e in events)
            storage.put_json("probe36c4/8ab05e2/ready.json", {"ready": True})
            storage.delete(row.proxy_key)
            assert not storage.exists(row.proxy_key)
    else:
        assert phase == 3 and not calls and not polished
        assert any(e["event"] == "POLISHED_SCRIPT_REUSED" for e in events)
        assert final.state == DurableJobState.COMPLETED and storage.exists(final.manifest_key)
        storage.delete("probe36c4/8ab05e2/ready.json")
    print(f"PROBE36 PASS phase={phase} calls={calls} polish={len(polished)}", flush=True)


def _run_startup_sequence() -> dict[str, Any]:
    """Ejecuta la secuencia ordenada de inicialización del servidor (protegida contra doble ejecución)."""
    global _STARTUP_COMPLETED
    with _STARTUP_LOCK:
        if _STARTUP_COMPLETED:
            return {"already_started": True, "interrupted_sqlite": 0, "recovery": {}}
        CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        JOBS_WORK_ROOT.mkdir(parents=True, exist_ok=True)
        if _STATE_BACKEND == "postgres":
            cm = getattr(_STATE_REPOSITORY, "_conn_manager", None)
            if cm is not None and hasattr(cm, "reopen"):
                cm.reopen()
            apply_mig_fn = getattr(_STATE_REPOSITORY, "apply_migrations", None)
            if callable(apply_mig_fn):
                apply_mig_fn()
            set_quota_state_repository(_STATE_REPOSITORY)
            try:
                expire_stale_gemini_reservations(state_repository=_STATE_REPOSITORY)
            except Exception:
                pass
        _cleanup_abandoned_uploads()
        interrupted = mark_interrupted_jobs_on_startup()
        if os.getenv("RENDER_SERVICE_ID") == "srv-dcrhko8m7kps739bq6mg":
            _staging_recovery_probe()
            recovery = dict(enqueued=[], marked_failed=[], corrupt=[], inconsistent=[])
        else:
            recovery = recover_and_enqueue_durable_jobs(enqueue=True)
        _STARTUP_COMPLETED = True
        log_memory_snapshot("startup_ready", extra={"state_backend": _STATE_BACKEND})
        if interrupted or recovery["enqueued"] or recovery["marked_failed"] or recovery["corrupt"] or recovery["inconsistent"]:
            print(
                f"[STARTUP] {interrupted} trabajos SQLite marcados como interrumpidos; "
                f"durables reanudados={len(recovery['enqueued'])}, irrecuperables={len(recovery['marked_failed'])}, "
                f"inconsistentes={len(recovery['inconsistent'])}, corruptos={len(recovery['corrupt'])}."
            )
        return {"already_started": False, "interrupted_sqlite": interrupted, "recovery": recovery}


@asynccontextmanager
async def _app_lifespan(_app: FastAPI):
    global _STARTUP_COMPLETED
    try:
        _run_startup_sequence()
    except Exception as exc:
        print(f"[STARTUP] Error controlado durante inicialización lifespan ({type(exc).__name__}): {_sanitize_error_text(str(exc))}")
    try:
        yield
    finally:
        # Apagado ordenado: NO cancelar trabajos durables recuperables para que se reanuden en el próximo reinicio
        with _STARTUP_LOCK:
            _STARTUP_COMPLETED = False
        if _STATE_BACKEND == "postgres":
            for obj in (_STATE_REPOSITORY, _LEASE_COORDINATOR):
                close_fn = getattr(obj, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass


app = FastAPI(
    title="Sonora AD Backend",
    version="0.2.0",
    description="Backend seguro de audiodescripción/doblaje sincronizable (manifest.json + caché comunitaria).",
    lifespan=_app_lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "X-Client-Id",
        "X-Admin-Token",
        "X-Gemini-Api-Key",
        "X-Daily-Token-Limit",
    ],
)

# 1 worker concurrente para respetar RAM y límites RPM de la capa gratuita de Gemini
_EXECUTOR = ThreadPoolExecutor(max_workers=1)
_JOBS_LOCK = threading.RLock()
_JOBS: dict[str, dict[str, Any]] = {}
_ACTIVE_PROCS: dict[str, subprocess.Popen[str]] = {}
_CANCELLED_JOBS: set[str] = set()
_UPLOAD_DIRS: dict[str, Path] = {}

_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[str, collections.deque[float]] = {}

_SECRET_RE = re.compile(r"(AIza[0-9A-Za-z\-_]{20,}|Bearer\s+[0-9A-Za-z\-_\.]+)", re.IGNORECASE)
_ABS_PATH_RE = re.compile(r"([A-Za-z]:\\[^\s\"']+|/(?:app|home|tmp|var|etc|usr)/[^\s\"']+)")


def _env_int(name: str, default: int, min_val: int, max_val: int) -> int:
    try:
        val = int((os.getenv(name) or "").strip() or default)
    except ValueError:
        val = default
    return max(min_val, min(max_val, val))


def _env_bool(name: str, default: bool = False) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _sanitize_error_text(text: str, max_len: int = 280) -> str:
    cleaned = _SECRET_RE.sub("[REDACTED]", text or "")
    cleaned = _ABS_PATH_RE.sub("[server-path]", cleaned)
    return " ".join(cleaned.split())[:max_len]


def _hash_secret(secret_value: str) -> str:
    return hashlib.sha256(secret_value.encode("utf-8")).hexdigest()


def _get_client_ip(request: Request) -> str:
    """
    Extrae la IP real del cliente sin confiar ciegamente en X-Forwarded-For.
    - SONORA_TRUST_PROXY_HOPS=0 (por defecto): ignora X-Forwarded-For y usa request.client.host.
    - SONORA_TRUST_PROXY_HOPS=N (>0, ej. 1 en Render): toma el salto N desde la derecha (agregado por el proxy confiable).
    """
    trust_hops = _env_int("SONORA_TRUST_PROXY_HOPS", 0, 0, 5)
    direct_ip = (request.client.host if request.client else "") or "unknown"
    if trust_hops <= 0:
        return direct_ip
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if not xff:
        return direct_ip
    parts = [p.strip() for p in xff.split(",") if p.strip()]
    if not parts:
        return direct_ip
    idx = max(0, len(parts) - trust_hops)
    return parts[idx]


def _cleanup_abandoned_uploads() -> None:
    for item in JOBS_WORK_ROOT.glob("upload_*"):
        if item.is_dir():
            shutil.rmtree(item, ignore_errors=True)


def recover_and_enqueue_durable_jobs(
    *,
    enqueue: bool = True,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Recupera trabajos durables interrumpidos al iniciar el servidor (idempotente y aislado por trabajo).

    - Usa `StateRepository` y `LeaseCoordinator` como fuente de verdad.
    - Si un trabajo activo tiene un lease vigente no expirado, se omite (otro worker lo posee).
    - Aísla excepciones por registro: un trabajo corrupto o inconsistente nunca bloquea los demás.
    - No reanuda trabajos COMPLETED (con manifest válido), CANCELLED ni FAILED.
    - Detecta COMPLETED sin manifest o con manifest corrupto sin forzar transiciones ilegales.
    - Marca FAILED explícito si el proxy falta o su SHA-256 es inválido en trabajos activos/RECOVERABLE.
    - Encola únicamente trabajos recuperables válidos sin duplicarlos.
    """
    summary: dict[str, Any] = {
        "examined": 0,
        "enqueued": [],
        "marked_failed": [],
        "skipped": [],
        "completed_skipped": [],
        "cancelled_skipped": [],
        "active_lease_skipped": [],
        "inconsistent": [],
        "corrupt": [],
        "errors": [],
    }
    repo = _effective_state_repository()
    lc: LeaseCoordinator = getattr(repo, "leases", None) or _LEASE_COORDINATOR
    use_repo_scan = _STATE_BACKEND == "postgres" or type(repo).__name__ == "PostgresStateRepository"
    if use_repo_scan:
        candidate_ids = [r.job_id for r in repo.list_recoverable_jobs()]
    else:
        state_keys = [k for k in _DURABLE_STORAGE.list_keys("jobs/") if k.endswith("/state.json")]
        candidate_ids = [
            (k.split("/")[1] if len(k.split("/")) >= 3 else k)
            for k in state_keys
        ]
    for fallback_job_id in candidate_ids:
        summary["examined"] += 1
        rec: DurableJobRecord | None = None
        current_op = "load_state"
        try:
            rec = repo.get_job(fallback_job_id)
            if rec is None:
                continue

            if rec.state == DurableJobState.CANCELLED:
                summary["cancelled_skipped"].append(rec.job_id)
                summary["skipped"].append(rec.job_id)
                continue

            if rec.state == DurableJobState.FAILED:
                summary["skipped"].append(rec.job_id)
                continue

            if rec.state == DurableJobState.COMPLETED:
                current_op = "verify_completed_manifest"
                manifest_ok = False
                manifest_issue = "manifest_missing"
                if rec.manifest_key and _DURABLE_STORAGE.exists(rec.manifest_key):
                    try:
                        m_payload = _DURABLE_STORAGE.get_json(rec.manifest_key)
                        if isinstance(m_payload, dict) and m_payload.get("video_id") == rec.work_id:
                            manifest_ok = True
                        else:
                            manifest_issue = "manifest_video_id_mismatch"
                    except CorruptStoredObjectError:
                        manifest_issue = "manifest_corrupt"
                if manifest_ok:
                    summary["completed_skipped"].append(rec.job_id)
                    summary["skipped"].append(rec.job_id)
                else:
                    # No forzar transición ilegal sobre TERMINAL_PROTECTED_STATES; preservar checkpoints y registrar inconsistencia
                    err_info = {
                        "job_id": rec.job_id,
                        "work_id": rec.work_id,
                        "previous_state": rec.state.value,
                        "operation": current_op,
                        "error_type": manifest_issue,
                        "outcome": "inconsistent_preserved",
                    }
                    summary["inconsistent"].append(rec.job_id)
                    summary["errors"].append(err_info)
                    emit_pipeline_event(
                        "RECOVERY_INCONSISTENT_COMPLETED",
                        job_id=rec.job_id,
                        events_sink=_LOCAL_EVENTS_SINK,
                        work_id=rec.work_id,
                        reason=manifest_issue,
                    )
                continue

            if rec.state not in INTERRUPTED_ACTIVE_STATES and rec.state != DurableJobState.RECOVERABLE:
                summary["skipped"].append(rec.job_id)
                continue

            # Si otro worker posee un lease vigente no expirado, NO interferir ni marcar RECOVERABLE
            if lc.get_active_lease(rec.job_id, now_ts=now_ts) is not None or _CHECKPOINT_MANAGER.has_active_job_lease(rec.job_id, now_ts=now_ts):
                summary["active_lease_skipped"].append(rec.job_id)
                summary["skipped"].append(rec.job_id)
                continue

            # Verificar existencia e integridad SHA-256 del proxy antes de reanudar
            current_op = "verify_proxy"
            has_polished_no_proxy = rec.mode != "ad" and _has_valid_polished_script(
                _DURABLE_STORAGE,
                rec,
                checkpoint_manager=_CHECKPOINT_MANAGER,
                events_sink=_LOCAL_EVENTS_SINK,
            )
            if not rec.proxy_key or not _DURABLE_STORAGE.exists(rec.proxy_key):
                if not has_polished_no_proxy:
                    repo.mark_job_failed(
                        rec.job_id,
                        error_report={"code": "proxy_missing", "detail": "Proxy ausente tras reinicio; trabajo irrecuperable."},
                        progress_message="No se pudo recuperar el trabajo: falta el archivo proxy.",
                        events_sink=_LOCAL_EVENTS_SINK,
                    )
                    summary["marked_failed"].append(rec.job_id)
                    continue
            elif not _verify_stored_proxy_via_storage(_DURABLE_STORAGE, rec):
                repo.mark_job_failed(
                    rec.job_id,
                    error_report={"code": "proxy_hash_mismatch", "detail": "SHA-256 del proxy incompatible tras reinicio."},
                    progress_message="No se pudo recuperar el trabajo: integridad del proxy comprometida.",
                    events_sink=_LOCAL_EVENTS_SINK,
                )
                summary["marked_failed"].append(rec.job_id)
                continue

            current_op = "transition_recoverable"
            if rec.state in INTERRUPTED_ACTIVE_STATES:
                rec = repo.mark_job_recoverable(
                    rec.job_id,
                    progress_message="Trabajo recuperable tras reinicio del servidor.",
                    events_sink=_LOCAL_EVENTS_SINK,
                )

            # Restaurar relación de propiedad en SQLite desde almacenamiento durable
            if rec.source_kind == "local" and rec.owner_id:
                register_package_owner(rec.work_id, rec.owner_id, "local")

            current_op = "enqueue_recovery"
            with _JOBS_LOCK:
                if (
                    rec.job_id in _ENQUEUED_DURABLE_JOBS
                    or lc.get_active_lease(rec.job_id, now_ts=now_ts) is not None
                    or _CHECKPOINT_MANAGER.has_active_job_lease(rec.job_id, now_ts=now_ts)
                ):
                    summary["skipped"].append(rec.job_id)
                    continue
                job_record = {
                    "job_id": rec.job_id,
                    "owner_id": rec.owner_id,
                    "video_id": rec.work_id,
                    "mode": rec.mode,
                    "source_type": rec.source_kind,
                    "status": "queued",
                    "durable_state": rec.state.value,
                    "cached": False,
                    "progress_percent": max(15, rec.progress_percent),
                    "progress_message": "Reanudando trabajo desde último bloque guardado...",
                    "live_summary": "",
                    "created_at": rec.created_at,
                }
                _JOBS[rec.job_id] = job_record
                upsert_job_record(job_record)
                if enqueue:
                    _ENQUEUED_DURABLE_JOBS.add(rec.job_id)

            if enqueue:
                params = rec.processing_params or {}
                req = CreateJobRequest(
                    url=rec.original_filename or f"{rec.work_id}.mp4",
                    mode=rec.mode,  # type: ignore[arg-type]
                    tts_provider="device",
                    general=bool(params.get("general", True)),
                    extended_ad=bool(params.get("extended_ad", False)),
                )
                _EXECUTOR.submit(
                    _run_overlay_job,
                    rec.job_id,
                    rec.work_id,
                    req,
                    is_local=True,
                    upload_dir=None,
                )
                summary["enqueued"].append(rec.job_id)
        except (CorruptStoredObjectError, IncompatibleSchemaVersionError) as exc:
            summary["corrupt"].append(fallback_job_id)
            summary["errors"].append(
                {
                    "job_id": fallback_job_id,
                    "work_id": rec.work_id if rec is not None else None,
                    "previous_state": rec.state.value if rec is not None else "UNKNOWN",
                    "operation": current_op,
                    "error_type": type(exc).__name__,
                    "outcome": "skipped_corrupt",
                }
            )
            emit_pipeline_event(
                "RECOVERY_JOB_CORRUPT",
                job_id=fallback_job_id,
                events_sink=_LOCAL_EVENTS_SINK,
                operation=current_op,
                error_type=type(exc).__name__,
            )
        except Exception as exc:
            summary["errors"].append(
                {
                    "job_id": rec.job_id if rec is not None else fallback_job_id,
                    "work_id": rec.work_id if rec is not None else None,
                    "previous_state": rec.state.value if rec is not None else "UNKNOWN",
                    "operation": current_op,
                    "error_type": type(exc).__name__,
                    "outcome": "isolated_error",
                }
            )
            emit_pipeline_event(
                "RECOVERY_JOB_ERROR",
                job_id=rec.job_id if rec is not None else fallback_job_id,
                events_sink=_LOCAL_EVENTS_SINK,
                operation=current_op,
                error_type=type(exc).__name__,
            )
    return summary


def _extract_bearer(authorization: str | None) -> str:
    if not authorization:
        return ""
    parts = authorization.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return ""


def _authenticate_verified_client(
    x_client_id: str | None,
    authorization: str | None,
) -> str:
    """
    Verifica identidad emitida por el servidor:
    - X-Client-Id debe existir en client_credentials (no se aceptan IDs arbitrarios).
    - Authorization: Bearer <client_secret> debe coincidir en tiempo constante con secret_hash.
    - La credencial no debe estar revocada.
    """
    client_id = (x_client_id or "").strip()
    secret = _extract_bearer(authorization)
    if not client_id or not secret:
        raise HTTPException(
            status_code=401,
            detail="Autenticación requerida: registra la instalación en /auth/register y envía X-Client-Id + Authorization Bearer.",
        )

    if _STATE_BACKEND == "postgres":
        try:
            verified = _STATE_REPOSITORY.verify_client_credentials(client_id, secret)
        except StateRepositoryUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail="Servicio de autenticación temporalmente indisponible. Intenta nuevamente más tarde.",
            ) from exc
        if not verified:
            raise HTTPException(status_code=401, detail="Credencial de cliente inválida o revocada.")
        return client_id

    cred = get_client_credential(client_id)
    if cred is None:
        raise HTTPException(status_code=401, detail="Credencial de cliente no reconocida.")
    if cred["revoked"]:
        raise HTTPException(status_code=401, detail="Credencial de cliente revocada.")

    provided_hash = _hash_secret(secret)
    if not hmac.compare_digest(provided_hash, cred["secret_hash"]):
        raise HTTPException(status_code=401, detail="Credencial de cliente inválida.")

    touch_client_last_seen(client_id)
    return client_id


def _enforce_rate_limit(key: str, bucket: str, max_requests: int, window_sec: float = 60.0) -> None:
    now = time.monotonic()
    full_key = f"{bucket}:{key}"
    with _RATE_LOCK:
        dq = _RATE_BUCKETS.setdefault(full_key, collections.deque())
        while dq and (now - dq[0]) > window_sec:
            dq.popleft()
        if len(dq) >= max_requests:
            raise HTTPException(
                status_code=429,
                detail="Límite de solicitudes excedido. Espera unos segundos e intenta nuevamente.",
            )
        dq.append(now)


def _enforce_combined_rate_limit(
    client_ip: str,
    caller_id: str,
    bucket: str,
    ip_limit_per_min: int,
    client_limit_per_min: int,
) -> None:
    """Aplica rate-limit simultáneo por IP y por identidad verificada para impedir bypass por rotación."""
    _enforce_rate_limit(client_ip, f"ip:{bucket}", ip_limit_per_min, window_sec=60.0)
    if caller_id:
        _enforce_rate_limit(caller_id, f"cid:{bucket}", client_limit_per_min, window_sec=60.0)


def _enforce_queue_limit() -> None:
    max_queue = _env_int("SONORA_MAX_QUEUE_SIZE", 10, 1, 100)
    with _JOBS_LOCK:
        active = sum(1 for j in _JOBS.values() if j.get("status") in ("queued", "processing"))
    if active >= max_queue:
        raise HTTPException(
            status_code=429,
            detail=f"La cola del servidor está llena ({active}/{max_queue}). Intenta en unos minutos.",
        )


def _parse_daily_token_limit(raw_val: str | int | None) -> int | None:
    if raw_val is None:
        return None
    try:
        parsed = int(str(raw_val).strip())
        return parsed if parsed > 0 else None
    except ValueError:
        return None


def _quota_scope_for_key(byok_key: str | None) -> str:
    clean = (byok_key or "").strip()
    if not clean:
        return "server"
    digest = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:12]
    return f"byok:{digest}"


def _public_job_view(job: dict[str, Any]) -> dict[str, Any]:
    view = {
        "job_id": job["job_id"],
        "video_id": job["video_id"],
        "mode": job.get("mode", "both"),
        "status": job["status"],
        "cached": bool(job.get("cached", False)),
        "progress_percent": int(job.get("progress_percent", 0)),
        "progress_message": str(job.get("progress_message", "")),
        "live_summary": str(job.get("live_summary", "")),
    }
    if job.get("durable_state"):
        view["durable_state"] = str(job["durable_state"])
    return view


def _durable_record_to_job_dict(rec: DurableJobRecord, *, live_ram_job: dict[str, Any] | None = None) -> dict[str, Any]:
    """Convierte DurableJobRecord al contrato retrocompatible consumido por Android sin polling infinito."""
    is_actively_queued_or_running = (
        rec.job_id in _ENQUEUED_DURABLE_JOBS
        or _CHECKPOINT_MANAGER.has_active_job_lease(rec.job_id)
        or (live_ram_job is not None and live_ram_job.get("status") in ("queued", "processing"))
    )
    if rec.state == DurableJobState.COMPLETED:
        has_valid_manifest = bool(rec.manifest_key and _DURABLE_STORAGE.exists(rec.manifest_key)) or (
            (_package_dir_for_youtube(rec.work_id) / "manifest.json").exists()
        )
        status = "completed" if has_valid_manifest else "failed"
        msg = rec.progress_message if has_valid_manifest else "El trabajo terminó sin manifest.json verificable."
        pct = 100 if has_valid_manifest else rec.progress_percent
    elif rec.state == DurableJobState.CANCELLED:
        status = "cancelled"
        msg = rec.progress_message or "Trabajo cancelado por el usuario."
        pct = rec.progress_percent
    elif rec.state == DurableJobState.FAILED:
        status = "failed"
        msg = rec.progress_message or "No se pudo completar el procesamiento."
        pct = rec.progress_percent
    elif rec.state == DurableJobState.RECOVERABLE:
        if is_actively_queued_or_running:
            status = "processing"
            msg = (
                (live_ram_job.get("progress_message") if live_ram_job else None)
                or rec.progress_message
                or "Reanudando trabajo desde último bloque guardado..."
            )
            pct = max(rec.progress_percent, int(live_ram_job.get("progress_percent", 0)) if live_ram_job else 0)
        else:
            status = "failed"
            msg = rec.progress_message or "Trabajo interrumpido; bloques previos guardados y recuperables."
            pct = rec.progress_percent
    elif rec.state in (DurableJobState.CREATED, DurableJobState.UPLOADED, DurableJobState.QUEUED):
        status = "queued"
        msg = rec.progress_message or "En cola para análisis..."
        pct = rec.progress_percent
    else:
        status = "processing"
        msg = (
            (live_ram_job.get("progress_message") if live_ram_job else None)
            or rec.progress_message
            or "Analizando bloques con Gemini..."
        )
        pct = max(rec.progress_percent, int(live_ram_job.get("progress_percent", 0)) if live_ram_job else 0)

    return {
        "job_id": rec.job_id,
        "owner_id": rec.owner_id,
        "video_id": rec.work_id,
        "mode": rec.mode,
        "source_type": rec.source_kind,
        "status": status,
        "durable_state": rec.state.value,
        "cached": False,
        "progress_percent": pct,
        "progress_message": msg,
        "live_summary": str(live_ram_job.get("live_summary", "")) if live_ram_job else "",
        "created_at": rec.created_at,
    }


class CreateJobRequest(BaseModel):
    url: str = Field(..., description="Enlace de YouTube (youtube.com o youtu.be).")
    mode: Literal["dub", "ad", "both"] = "both"
    tts_provider: Literal["device", "auto", "edge", "google", "azure"] = "device"
    general: bool = True
    extended_ad: bool = False
    daily_token_limit: int | None = Field(
        default=None,
        description="Tope diario de tokens configurado por el usuario en Android.",
    )
    gemini_api_key: str | None = Field(
        default=None,
        description="Clave gratuita opcional BYOK (solo en memoria; se prefiere X-Gemini-Api-Key).",
    )


def _safe_video_id(video_id: str) -> str:
    cleaned = video_id.strip()
    if not cleaned or any(ch in cleaned for ch in ("/", "\\", "..")) or len(cleaned) > 80:
        raise HTTPException(status_code=400, detail="video_id inválido.")
    return cleaned


def _package_dir_for_youtube(video_id: str) -> Path:
    return CACHE_ROOT / _safe_video_id(video_id)


def _read_manifest(pkg_dir: Path, video_id: str | None = None) -> dict[str, Any] | None:
    manifest_path = pkg_dir / "manifest.json"
    if not manifest_path.exists() and video_id and not video_id.startswith("local_"):
        restore_manifest_from_r2(video_id, pkg_dir)
    if not manifest_path.exists():
        return None
    try:
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _update_job(job_id: str, **updates: Any) -> None:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is not None:
            job.update(updates)
            upsert_job_record(job)


def _terminate_process_tree(proc: subprocess.Popen[str] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=3.0)
        except Exception:
            pass
    except Exception:
        pass


def _estimate_progress_from_line(line: str, current_pct: int) -> tuple[int, str | None]:
    low = line.lower()
    if "[subtítulos yt]" in low:
        if "traduciendo" in low:
            return max(current_pct, 55), "Traduciendo subtítulos de YouTube al español (solo texto)..."
        if "ya es español" in low:
            return max(current_pct, 85), "Subtítulos en español listos (0 tokens de Gemini)..."
        return max(current_pct, 35), "Subtítulos de YouTube extraídos..."
    if "[1/5]" in line:
        return max(current_pct, 10), "Buscando subtítulos y enlace de YouTube..."
    if "[download]" in low and "%" in line:
        m = re.search(r"(\d+(?:\.\d+)?)%", line)
        if m:
            dl_pct = float(m.group(1))
            mapped = int(10 + (dl_pct * 0.20))
            return max(current_pct, min(30, mapped)), f"Descargando video ({int(dl_pct)}%)..."
    if "[2/5]" in line:
        return max(current_pct, 32), "Preparando video para análisis..."
    if "[3/5]" in line:
        return max(current_pct, 38), "Analizando video con Gemini (API gratuita)..."
    if "bloque" in low or "[gemini:" in low:
        m = re.search(r"(\d+)\s*/\s*(\d+)", line)
        if m:
            cur_b, tot_b = int(m.group(1)), max(1, int(m.group(2)))
            mapped = int(40 + (cur_b / tot_b) * 45)
            return max(current_pct, min(88, mapped)), f"Analizando bloque {cur_b} de {tot_b} con Gemini..."
        return max(current_pct, min(85, current_pct + 4)), "Analizando escenas y diálogos con Gemini..."
    if "[4/5]" in line:
        return max(current_pct, 90), "Preparando guion para TTS ilimitado de Android..."
    if "[5/5]" in line:
        return max(current_pct, 95), "Exportando paquete ligero manifest.json..."
    return current_pct, None


def _run_overlay_job(
    job_id: str,
    video_id: str,
    req: CreateJobRequest,
    *,
    is_local: bool = False,
    upload_dir: Path | None = None,
    byok_key: str | None = None,
    daily_token_limit: int | None = None,
) -> None:
    job_dir = JOBS_WORK_ROOT / f"{video_id}_{req.mode}"
    target_cache_dir = _package_dir_for_youtube(video_id)
    job_timeout_sec = _env_int("SONORA_JOB_TIMEOUT_SEC", 900, 30, 3600)
    proc: subprocess.Popen[str] | None = None

    if is_local:
        # Ruta obligatoria para trabajos locales (Fase 3.4C): siempre usar pipeline durable con checkpoints
        worker_id = f"worker-{job_id}-{uuid.uuid4().hex[:6]}"
        live_summaries_local: list[str] = []

        def _is_cancelled() -> bool:
            with _JOBS_LOCK:
                if job_id in _CANCELLED_JOBS:
                    return True
            try:
                cur_d = _effective_state_repository().get_job(job_id)
                return cur_d is not None and cur_d.state == DurableJobState.CANCELLED
            except Exception:
                return False

        def _sync_progress(new_pct: int, new_msg: str, chunk_sum: str = "") -> None:
            if chunk_sum and chunk_sum.strip():
                live_summaries_local.append(chunk_sum.strip())
            _update_job(
                job_id,
                status="processing",
                progress_percent=new_pct,
                progress_message=new_msg,
                live_summary=" ".join(live_summaries_local),
            )

        try:
            if _is_cancelled():
                try:
                    _DURABLE_JOB_STORE.transition_state(
                        job_id,
                        DurableJobState.CANCELLED,
                        progress_message="Trabajo cancelado por el usuario antes de iniciar.",
                        events_sink=_LOCAL_EVENTS_SINK,
                    )
                except Exception:
                    pass
                _update_job(
                    job_id,
                    status="cancelled",
                    progress_message="Trabajo cancelado por el usuario antes de iniciar.",
                )
                return

            _update_job(
                job_id,
                status="processing",
                progress_percent=18,
                progress_message="Iniciando análisis durable por bloques...",
                live_summary="",
            )
            final_rec = execute_durable_local_pipeline(
                job_id,
                storage=_DURABLE_STORAGE,
                job_store=_DURABLE_JOB_STORE,
                checkpoint_manager=_CHECKPOINT_MANAGER,
                title_identifier=_TITLE_IDENTIFIER,
                chunk_executor=_LOCAL_CHUNK_EXECUTOR_OVERRIDE,
                polish_executor=_LOCAL_POLISH_EXECUTOR_OVERRIDE,
                duration_override=_LOCAL_DURATION_OVERRIDE,
                worker_id=worker_id,
                events_sink=_LOCAL_EVENTS_SINK,
                target_overlay_root=CACHE_ROOT,
                cancel_check=_is_cancelled,
                on_progress=_sync_progress,
                byok_key=byok_key,
                daily_token_limit=daily_token_limit,
            )
            if final_rec.state == DurableJobState.COMPLETED:
                _update_job(
                    job_id,
                    status="completed",
                    progress_percent=100,
                    progress_message="¡Listo! Pista preparada correctamente.",
                    live_summary=" ".join(live_summaries_local),
                )
            elif final_rec.state == DurableJobState.CANCELLED:
                _update_job(
                    job_id,
                    status="cancelled",
                    progress_percent=final_rec.progress_percent,
                    progress_message="Trabajo cancelado por el usuario.",
                )
            elif final_rec.state == DurableJobState.FAILED:
                _update_job(
                    job_id,
                    status="failed",
                    progress_percent=final_rec.progress_percent,
                    progress_message=final_rec.progress_message or "Error en el procesamiento durable.",
                )
            else:
                _update_job(
                    job_id,
                    status="failed",
                    progress_percent=final_rec.progress_percent,
                    progress_message=final_rec.progress_message or "Trabajo interrumpido; bloques previos guardados.",
                )
        except LeaseError:
            # Pérdida de lease: NO marcar como failed porque otro worker puede controlar el trabajo
            pass
        except Exception as exc:
            cur_after = None
            try:
                cur_after = _effective_state_repository().get_job(job_id)
            except Exception:
                cur_after = None
            if cur_after is not None and cur_after.state == DurableJobState.RECOVERABLE:
                _update_job(
                    job_id,
                    status="failed",
                    progress_percent=cur_after.progress_percent,
                    progress_message=f"Interrupción temporal (bloques previos guardados): {_sanitize_error_text(str(exc))}",
                )
            else:
                _update_job(
                    job_id,
                    status="failed",
                    progress_message=f"Error temporal: {_sanitize_error_text(str(exc))}",
                )
        finally:
            with _JOBS_LOCK:
                _ACTIVE_PROCS.pop(job_id, None)
                _UPLOAD_DIRS.pop(job_id, None)
                _ENQUEUED_DURABLE_JOBS.discard(job_id)
            if upload_dir is not None:
                shutil.rmtree(upload_dir, ignore_errors=True)
        return

    try:
        with _JOBS_LOCK:
            if job_id in _CANCELLED_JOBS:
                _update_job(
                    job_id,
                    status="cancelled",
                    progress_message="Trabajo cancelado por el usuario antes de iniciar.",
                )
                return

        job_dir.mkdir(parents=True, exist_ok=True)
        pct = 15 if is_local else 5
        live_summaries: list[str] = []
        _update_job(
            job_id,
            status="processing",
            progress_percent=pct,
            progress_message="Iniciando procesamiento gratuito...",
            live_summary="",
        )

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8:replace"
        if byok_key and byok_key.strip():
            env["GEMINI_API_KEY"] = byok_key.strip()
            env["GEMINI_BYOK_MODE"] = "1"
        else:
            env.pop("GEMINI_BYOK_MODE", None)
        if daily_token_limit is not None and daily_token_limit > 0:
            env["GEMINI_EFFECTIVE_MAX_TOKENS"] = str(daily_token_limit)
        else:
            env.pop("GEMINI_EFFECTIVE_MAX_TOKENS", None)

        cmd = [
            sys.executable,
            "-u",
            str(PROJECT_ROOT / "main.py"),
            "--input",
            req.url.strip(),
            "--mode",
            req.mode,
            "--tts-provider",
            req.tts_provider,
            "--output-dir",
            str(job_dir),
            "--output-file",
            str(target_cache_dir),
            "--export-overlay",
            "--video-id-override",
            video_id,
        ]
        if not is_local and req.url.strip().startswith(("http://", "https://")):
            cmd.extend(["--source-url", req.url.strip()])
        if req.general:
            cmd.append("--general")
        if req.extended_ad:
            cmd.append("--extended-ad")

        proc = subprocess.Popen(
            cmd,
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        with _JOBS_LOCK:
            if job_id in _CANCELLED_JOBS:
                _terminate_process_tree(proc)
                _update_job(job_id, status="cancelled", progress_message="Trabajo cancelado por el usuario.")
                return
            _ACTIVE_PROCS[job_id] = proc

        timed_out = threading.Event()

        def _watchdog() -> None:
            timed_out.set()
            _terminate_process_tree(proc)

        timer = threading.Timer(float(job_timeout_sec), _watchdog)
        timer.daemon = True
        timer.start()

        tail_lines: list[str] = []
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                with _JOBS_LOCK:
                    if job_id in _CANCELLED_JOBS:
                        _terminate_process_tree(proc)
                        break
                clean_line = raw_line.strip()
                if not clean_line:
                    continue
                if clean_line.startswith("[SUMMARY_CHUNK] "):
                    chunk_summary = clean_line.removeprefix("[SUMMARY_CHUNK] ").strip()
                    if chunk_summary:
                        live_summaries.append(chunk_summary)
                        _update_job(job_id, live_summary=" ".join(live_summaries))
                    continue
                tail_lines.append(_sanitize_error_text(clean_line, max_len=240))
                if len(tail_lines) > 25:
                    tail_lines.pop(0)
                new_pct, new_msg = _estimate_progress_from_line(clean_line, pct)
                if new_pct != pct or new_msg is not None:
                    pct = new_pct
                    updates: dict[str, Any] = {"progress_percent": pct}
                    if new_msg:
                        updates["progress_message"] = new_msg
                    _update_job(job_id, **updates)
            returncode = proc.wait()
        finally:
            timer.cancel()

        with _JOBS_LOCK:
            was_cancelled = job_id in _CANCELLED_JOBS

        if was_cancelled:
            shutil.rmtree(job_dir, ignore_errors=True)
            _update_job(job_id, status="cancelled", progress_message="Trabajo cancelado por el usuario.")
            return

        if timed_out.is_set():
            shutil.rmtree(job_dir, ignore_errors=True)
            _update_job(
                job_id,
                status="failed",
                progress_percent=pct,
                progress_message=f"Tiempo máximo de procesamiento excedido ({job_timeout_sec}s).",
            )
            return

        if returncode != 0:
            err_tail = _sanitize_error_text(" | ".join(tail_lines[-4:])) or "Error desconocido"
            if is_local:
                shutil.rmtree(job_dir, ignore_errors=True)
            _update_job(
                job_id,
                status="failed",
                progress_percent=pct,
                progress_message=f"Error temporal: {err_tail}",
            )
            return

        shutil.rmtree(job_dir, ignore_errors=True)

        if not (target_cache_dir / "manifest.json").exists():
            _update_job(
                job_id,
                status="failed",
                progress_percent=pct,
                progress_message="El proceso terminó sin generar manifest.json.",
            )
            return

        if not is_local:
            published_ok = publish_youtube_catalog_entry(
                video_id,
                target_cache_dir / "manifest.json",
                pkg_dir=target_cache_dir,
            )
            if not published_ok:
                print(f"[Catalog] Aviso: paquete {video_id} disponible localmente pero pendiente de sincronización en R2.")

        _update_job(
            job_id,
            status="completed",
            progress_percent=100,
            progress_message="¡Listo! Pista preparada correctamente.",
        )
    except Exception as exc:
        if is_local:
            shutil.rmtree(job_dir, ignore_errors=True)
        _update_job(
            job_id,
            status="failed",
            progress_message=f"Error interno: {_sanitize_error_text(str(exc))}",
        )
    finally:
        with _JOBS_LOCK:
            _ACTIVE_PROCS.pop(job_id, None)
            _UPLOAD_DIRS.pop(job_id, None)
        if upload_dir is not None:
            shutil.rmtree(upload_dir, ignore_errors=True)


# ---------- Registro y revocación de credenciales por instalación ----------

@app.post("/auth/register")
def register_installation(request: Request) -> dict[str, Any]:
    """Emite una credencial individual verificable y revocable por instalación (sin clave maestra en APK)."""
    client_ip = _get_client_ip(request)
    reg_limit = _env_int("SONORA_REGISTER_LIMIT_PER_HOUR", 10, 1, 200)
    _enforce_rate_limit(client_ip, "ip:register", reg_limit, window_sec=3600.0)

    client_id = f"inst_{secrets.token_hex(12)}"
    client_secret = secrets.token_urlsafe(32)
    if _STATE_BACKEND == "postgres":
        try:
            _STATE_REPOSITORY.register_client(
                client_id=client_id,
                client_secret=client_secret,
                ip_hash=_hash_secret(client_ip)[:16],
            )
        except StateRepositoryUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail="Repositorio de credenciales temporalmente indisponible.",
            ) from exc
    else:
        create_client_credential(
            client_id=client_id,
            secret_hash=_hash_secret(client_secret),
            ip_hash=_hash_secret(client_ip)[:16],
        )
    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "token_type": "Bearer",
    }


@app.post("/admin/clients/{client_id}/revoke")
def admin_revoke_client(
    client_id: str,
    x_admin_token: str | None = Header(default=None),
) -> dict[str, Any]:
    """Revoca inmediatamente una credencial de instalación (requiere SONORA_ADMIN_TOKEN en el servidor)."""
    admin_token = (os.getenv("SONORA_ADMIN_TOKEN") or "").strip()
    if not admin_token:
        raise HTTPException(status_code=403, detail="Endpoint administrativo deshabilitado.")
    if not x_admin_token or not hmac.compare_digest(x_admin_token.strip(), admin_token):
        raise HTTPException(status_code=401, detail="Token administrativo inválido.")
    if _STATE_BACKEND == "postgres":
        try:
            revoked = _STATE_REPOSITORY.revoke_client(client_id.strip())
        except StateRepositoryUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail="Repositorio de credenciales temporalmente indisponible.",
            ) from exc
    else:
        revoked = revoke_client_credential(client_id.strip())
    if not revoked:
        raise HTTPException(status_code=404, detail="Credencial no encontrada.")
    return {"revoked": True, "client_id": client_id.strip()}


# ---------- Salud y catálogo público ----------

@app.get("/health")
def health() -> dict[str, Any]:
    gemini_usage = get_daily_gemini_usage(scope="server")
    tts_chars, tts_reqs, tts_limit = get_monthly_google_usage()
    cached_count = sum(
        1
        for d in CACHE_ROOT.iterdir()
        if d.is_dir() and not d.name.startswith("local_") and (d / "manifest.json").exists()
    )
    pot_status = check_pot_provider_health()
    return {
        "status": "ok",
        "cached_packages": cached_count,
        "pot_provider": {
            "enabled": pot_status["enabled"],
            "status": pot_status["status"],
            "latency_ms": pot_status["latency_ms"],
            "version": pot_status["version"],
        },
        "gemini_daily": gemini_usage,
        "google_tts_monthly": {
            "chars": tts_chars,
            "requests": tts_reqs,
            "limit": tts_limit,
        },
    }


@app.get("/catalog")
def list_catalog(
    request: Request,
    limit: int | None = None,
    offset: int = 0,
) -> dict[str, Any]:
    client_ip = _get_client_ip(request)
    _enforce_rate_limit(client_ip, "ip:catalog", _env_int("SONORA_IP_CATALOG_LIMIT_PER_MIN", 60, 10, 600))
    return get_public_catalog(CACHE_ROOT, limit=limit, offset=offset)


def _authorize_package_access(
    video_id: str,
    x_client_id: str | None,
    authorization: str | None,
) -> None:
    """Impide acceso cruzado a paquetes de videos locales privados entre distintos usuarios.
    Recupera la propiedad desde almacenamiento durable si SQLite efímero se reinició."""
    if video_id.startswith("local_"):
        caller_id = _authenticate_verified_client(x_client_id, authorization)
        owner = None if _STATE_BACKEND == "postgres" else get_package_owner(video_id)
        if owner is None:
            repo_owner = _effective_state_repository().get_package_owner(video_id)
            if repo_owner is not None and repo_owner.owner_id:
                owner = repo_owner.owner_id
                if _STATE_BACKEND != "postgres":
                    register_package_owner(video_id, owner, repo_owner.source_type or "local")
        if owner is None or owner != caller_id:
            raise HTTPException(status_code=403, detail="No tienes permiso para acceder a este video local.")


@app.get("/tracks/youtube/{video_id}")
def get_youtube_track(
    video_id: str,
    request: Request,
    x_client_id: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    client_ip = _get_client_ip(request)
    _enforce_rate_limit(client_ip, "ip:tracks", _env_int("SONORA_IP_TRACK_LIMIT_PER_MIN", 90, 10, 600))
    safe_id = _safe_video_id(video_id)
    _authorize_package_access(safe_id, x_client_id, authorization)
    pkg_dir = _package_dir_for_youtube(safe_id)
    manifest = _read_manifest(pkg_dir, video_id=safe_id)
    if manifest is None:
        durable_manifest = _DURABLE_STORAGE.get_json(_DURABLE_JOB_STORE.manifest_object_key(safe_id))
        if durable_manifest is not None:
            pkg_dir.mkdir(parents=True, exist_ok=True)
            (pkg_dir / "manifest.json").write_text(json.dumps(durable_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            manifest = durable_manifest
    if manifest is None:
        raise HTTPException(
            status_code=404,
            detail="Este video aún no está en la caché comunitaria. Puedes solicitar su generación gratuita.",
        )

    files: dict[str, str] = {}
    for track_key, info in (manifest.get("tracks") or {}).items():
        fname = info.get("file")
        if fname and (pkg_dir / fname).exists():
            files[track_key] = f"/tracks/youtube/{safe_id}/files/{fname}"

    return {
        "cached": True,
        "video_id": safe_id,
        "manifest_url": f"/tracks/youtube/{safe_id}/files/manifest.json",
        "track_urls": files,
        "manifest": manifest,
    }


@app.get("/tracks/youtube/{video_id}/files/{filename}")
def download_track_file(
    video_id: str,
    filename: str,
    request: Request,
    x_client_id: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> FileResponse:
    client_ip = _get_client_ip(request)
    _enforce_rate_limit(client_ip, "ip:tracks", _env_int("SONORA_IP_TRACK_LIMIT_PER_MIN", 90, 10, 600))
    safe_id = _safe_video_id(video_id)
    _authorize_package_access(safe_id, x_client_id, authorization)
    pkg_dir = _package_dir_for_youtube(safe_id)
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Nombre de archivo inválido.")
    target = (pkg_dir / filename).resolve()
    if not target.is_file() or target.parent != pkg_dir.resolve():
        raise HTTPException(status_code=404, detail="Archivo no encontrado.")
    return FileResponse(path=str(target), filename=filename)


# ---------- Creación, consulta y cancelación de trabajos ----------

@app.post("/jobs")
def create_job(
    req: CreateJobRequest,
    request: Request,
    response: Response,
    x_client_id: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
    x_gemini_api_key: str | None = Header(default=None),
    x_daily_token_limit: str | None = Header(default=None),
) -> dict[str, Any]:
    client_ip = _get_client_ip(request)
    allow_legacy = _env_bool("SONORA_ALLOW_LEGACY_PUBLIC_JOBS", default=False)

    if not x_client_id and not authorization and allow_legacy:
        # Ventana temporal opcional para APKs v0.1.0/v0.1.1-beta SOLO en YouTube público con límite estricto por IP
        caller_id = f"legacy_ip_{_hash_secret(client_ip)[:16]}"
        _enforce_rate_limit(client_ip, "ip:legacy_job", _env_int("SONORA_LEGACY_IP_LIMIT_PER_MIN", 5, 1, 20))
        response.headers["X-Sonora-Deprecation"] = "Actualiza tu APK de Sonora AD a la version mas reciente."
    else:
        caller_id = _authenticate_verified_client(x_client_id, authorization)
        _enforce_combined_rate_limit(
            client_ip=client_ip,
            caller_id=caller_id,
            bucket="create_job",
            ip_limit_per_min=_env_int("SONORA_IP_JOB_LIMIT_PER_MIN", 15, 2, 200),
            client_limit_per_min=_env_int("SONORA_RATE_LIMIT_PER_MIN", 15, 2, 200),
        )

    video_id = extract_youtube_video_id(req.url)
    if not video_id:
        raise HTTPException(
            status_code=400,
            detail="Solo se aceptan enlaces válidos de YouTube (youtube.com o youtu.be).",
        )

    # 1. Caché comunitaria: reutilizar si cubre el modo solicitado
    pkg_dir = _package_dir_for_youtube(video_id)
    cached_manifest = _read_manifest(pkg_dir, video_id=video_id)
    if cached_manifest is not None:
        cached_mode = cached_manifest.get("mode", "both")
        cached_segs = cached_manifest.get("segments") or []
        has_ad = any(s.get("type") == "ad" for s in cached_segs)
        has_dub = any(s.get("type") == "dialogue" for s in cached_segs)
        mode_satisfied = (
            (req.mode == "ad" and has_ad)
            or (req.mode == "dub" and has_dub)
            or (req.mode == "both" and cached_mode == "both" and has_ad and has_dub)
        )
        if mode_satisfied:
            return {
                "job_id": f"cached-{video_id}",
                "video_id": video_id,
                "mode": req.mode,
                "status": "completed",
                "cached": True,
                "progress_percent": 100,
                "progress_message": "Disponible al instante desde la caché comunitaria (0 tokens consumidos).",
                "live_summary": (cached_manifest.get("summary") or "").strip(),
            }

    byok_key = (x_gemini_api_key or req.gemini_api_key or "").strip() or None
    daily_limit = _parse_daily_token_limit(x_daily_token_limit) or _parse_daily_token_limit(req.daily_token_limit)
    quota_scope = _quota_scope_for_key(byok_key)

    try:
        check_gemini_quota_before_call(scope=quota_scope, max_tokens_override=daily_limit)
    except GeminiQuotaLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc

    with _JOBS_LOCK:
        for existing in _JOBS.values():
            if (
                existing.get("owner_id") == caller_id
                and existing.get("video_id") == video_id
                and existing.get("mode") == req.mode
                and existing.get("status") in ("queued", "processing")
            ):
                return _public_job_view(existing)

        _enforce_queue_limit()
        job_id = uuid.uuid4().hex[:12]
        job_record = {
            "job_id": job_id,
            "owner_id": caller_id,
            "video_id": video_id,
            "mode": req.mode,
            "source_type": "youtube",
            "status": "queued",
            "cached": False,
            "progress_percent": 2,
            "progress_message": "En cola para análisis gratuito...",
            "live_summary": "",
            "created_at": time.time(),
        }
        _JOBS[job_id] = job_record
        upsert_job_record(job_record)

    sanitized_req = CreateJobRequest(
        url=req.url,
        mode=req.mode,
        tts_provider=req.tts_provider,
        general=req.general,
        daily_token_limit=daily_limit,
        gemini_api_key=None,
    )
    _EXECUTOR.submit(
        _run_overlay_job,
        job_id,
        video_id,
        sanitized_req,
        is_local=False,
        upload_dir=None,
        byok_key=byok_key,
        daily_token_limit=daily_limit,
    )
    return _public_job_view(job_record)


@app.post("/jobs/upload")
async def create_local_upload_job(
    request: Request,
    filename: str = "video_local.mp4",
    mode: Literal["dub", "ad", "both"] = "both",
    extended_ad: bool = False,
    x_client_id: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
    x_gemini_api_key: str | None = Header(default=None),
    x_daily_token_limit: str | None = Header(default=None),
) -> dict[str, Any]:
    """Recibe un video local validando identidad, IP rate-limit, extensión, MIME, magic bytes y tamaño."""
    t_req_start = time.monotonic()
    req_id = uuid.uuid4().hex[:8]
    if "gemini_api_key" in request.query_params:
        raise HTTPException(
            status_code=400,
            detail="Por seguridad, no envíes gemini_api_key en la URL. Usa el encabezado X-Gemini-Api-Key.",
        )

    client_ip = _get_client_ip(request)
    caller_id = _authenticate_verified_client(x_client_id, authorization)
    _enforce_combined_rate_limit(
        client_ip=client_ip,
        caller_id=caller_id,
        bucket="upload",
        ip_limit_per_min=_env_int("SONORA_IP_UPLOAD_LIMIT_PER_MIN", 6, 1, 60),
        client_limit_per_min=_env_int("SONORA_CLIENT_UPLOAD_LIMIT_PER_MIN", 6, 1, 60),
    )

    # 1. Validar extensión y MIME antes de recibir el archivo
    safe_ext = Path(filename).suffix.lower() or ".mp4"
    safe_stem = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in Path(filename).stem)[:32] or "local_video"
    safe_name = f"{safe_stem}{safe_ext}"
    expected_len_raw = (request.headers.get("content-length") or "").strip()
    expected_bytes = int(expected_len_raw) if expected_len_raw.isdigit() else -1
    max_upload_bytes = _env_int("SONORA_MAX_UPLOAD_MB", 150, 1, 1024) * 1024 * 1024

    print(
        f"[UPLOAD req={req_id}] inicio file={safe_name} expected_bytes={expected_bytes} "
        f"transfer={request.headers.get('transfer-encoding', 'content-length')} mode={mode}"
    )

    if expected_bytes > max_upload_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"El archivo excede el tamaño máximo permitido ({max_upload_bytes // (1024 * 1024)} MB).",
        )

    meta_ok, meta_err = validate_upload_metadata(filename, request.headers.get("content-type"))
    if not meta_ok:
        print(f"[UPLOAD req={req_id}] rechazo_metadata detail={meta_err}")
        raise HTTPException(status_code=400, detail=meta_err)

    _enforce_queue_limit()

    byok_key = (x_gemini_api_key or "").strip() or None
    daily_limit = _parse_daily_token_limit(x_daily_token_limit)
    quota_scope = _quota_scope_for_key(byok_key)

    try:
        check_gemini_quota_before_call(scope=quota_scope, max_tokens_override=daily_limit)
    except GeminiQuotaLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc

    job_id = uuid.uuid4().hex[:12]
    video_id = f"local_{safe_stem}_{uuid.uuid4().hex[:12]}"
    upload_dir = JOBS_WORK_ROOT / f"upload_{job_id}"
    upload_dir.mkdir(parents=True, exist_ok=True)
    local_file = upload_dir / safe_name

    written = 0
    stream_hasher = hashlib.sha256()
    t_recv_start = time.monotonic()
    try:
        with local_file.open("wb") as f:
            async for chunk in request.stream():
                if not chunk:
                    continue
                written += len(chunk)
                if written > max_upload_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"El archivo excede el tamaño máximo permitido ({max_upload_bytes // (1024 * 1024)} MB).",
                    )
                stream_hasher.update(chunk)
                f.write(chunk)
    except HTTPException:
        shutil.rmtree(upload_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(upload_dir, ignore_errors=True)
        print(
            f"[UPLOAD req={req_id}] error_recepcion written={written} expected={expected_bytes} "
            f"err={type(exc).__name__}"
        )
        raise HTTPException(status_code=400, detail=f"Error al recibir el archivo: {_sanitize_error_text(str(exc))}") from exc

    stream_sha256 = stream_hasher.hexdigest()
    recv_ms = int((time.monotonic() - t_recv_start) * 1000)

    if not local_file.exists() or written < 1000:
        shutil.rmtree(upload_dir, ignore_errors=True)
        print(f"[UPLOAD req={req_id}] rechazo_tamano written={written} recv_ms={recv_ms}")
        raise HTTPException(status_code=400, detail="El archivo recibido está vacío o es demasiado pequeño.")

    # 2. Validar magic bytes / firma binaria multimedia en hilo de trabajo (sin bloquear el event loop)
    t_val_start = time.monotonic()
    sig_ok, sig_info = await asyncio.to_thread(validate_uploaded_file_signature, local_file)
    val_ms = int((time.monotonic() - t_val_start) * 1000)
    if not sig_ok:
        shutil.rmtree(upload_dir, ignore_errors=True)
        print(f"[UPLOAD req={req_id}] rechazo_firma val_ms={val_ms} detail={sig_info}")
        raise HTTPException(status_code=400, detail=sig_info)

    clean_original_filename = _strip_proxy_suffix_from_filename(filename)

    # 3. Persistencia inicial OBLIGATORIA en almacenamiento durable vía StateRepository (streaming, sin cargar todo en RAM)
    repo = _effective_state_repository()
    created_new_durable = False
    try:
        durable_rec, created_new_durable = await asyncio.to_thread(
            repo.create_job,
            job_id=job_id,
            work_id=video_id,
            owner_id=caller_id,
            source_kind="local",
            mode=mode,
            original_filename=clean_original_filename,
            proxy_sha256=stream_sha256,
            processing_params={"mode": mode, "extended_ad": extended_ad, "general": True, "analysis_fps": 1.0},
        )
        if not created_new_durable:
            # Deduplicación idempotente + reanudación segura de RECOVERABLE inactivo (D05)
            shutil.rmtree(upload_dir, ignore_errors=True)
            existing_id = durable_rec.job_id

            if durable_rec.state == DurableJobState.RECOVERABLE:
                # Verificar integridad del proxy durable antes de reanudar
                has_polished_no_proxy = durable_rec.mode != "ad" and _has_valid_polished_script(
                    _DURABLE_STORAGE,
                    durable_rec,
                    checkpoint_manager=_CHECKPOINT_MANAGER,
                    events_sink=_LOCAL_EVENTS_SINK,
                )
                if not durable_rec.proxy_key or not _DURABLE_STORAGE.exists(durable_rec.proxy_key):
                    if not has_polished_no_proxy:
                        await asyncio.to_thread(
                            repo.mark_job_failed,
                            existing_id,
                            error_report={"code": "proxy_missing", "detail": "Proxy ausente al reintentar recuperación."},
                            progress_message="No se pudo reanudar: falta el archivo proxy durable.",
                            events_sink=_LOCAL_EVENTS_SINK,
                        )
                        raise HTTPException(
                            status_code=503,
                            detail="No se pudo reanudar el trabajo: el proxy durable no está disponible.",
                        )
                elif not await asyncio.to_thread(_verify_stored_proxy_via_storage, _DURABLE_STORAGE, durable_rec):
                    await asyncio.to_thread(
                        repo.mark_job_failed,
                        existing_id,
                        error_report={"code": "proxy_hash_mismatch", "detail": "SHA-256 del proxy inválido al reintentar."},
                        progress_message="No se pudo reanudar: integridad del proxy comprometida.",
                        events_sink=_LOCAL_EVENTS_SINK,
                    )
                    raise HTTPException(
                        status_code=503,
                        detail="No se pudo reanudar el trabajo: el SHA-256 del proxy durable no coincide.",
                    )

                should_enqueue_retry = False
                retry_job_record: dict[str, Any] | None = None
                lc_eff: LeaseCoordinator = getattr(repo, "leases", None) or _LEASE_COORDINATOR
                with _JOBS_LOCK:
                    is_active = (
                        existing_id in _ENQUEUED_DURABLE_JOBS
                        or lc_eff.get_active_lease(existing_id) is not None
                        or _CHECKPOINT_MANAGER.has_active_job_lease(existing_id)
                    )
                    if not is_active:
                        _CANCELLED_JOBS.discard(existing_id)
                        _ENQUEUED_DURABLE_JOBS.add(existing_id)
                        should_enqueue_retry = True
                        retry_job_record = {
                            "job_id": existing_id,
                            "owner_id": durable_rec.owner_id,
                            "video_id": durable_rec.work_id,
                            "mode": durable_rec.mode,
                            "source_type": durable_rec.source_kind,
                            "status": "queued",
                            "durable_state": DurableJobState.RECOVERABLE.value,
                            "cached": False,
                            "progress_percent": max(15, durable_rec.progress_percent),
                            "progress_message": "Reanudando trabajo desde último bloque guardado...",
                            "live_summary": "",
                            "created_at": durable_rec.created_at,
                        }
                        _JOBS[existing_id] = retry_job_record
                    else:
                        ram_existing = _JOBS.get(existing_id)

                if should_enqueue_retry and retry_job_record is not None:
                    await asyncio.to_thread(register_package_owner, durable_rec.work_id, durable_rec.owner_id, "local")
                    await asyncio.to_thread(upsert_job_record, retry_job_record)
                    retry_params = durable_rec.processing_params or {}
                    retry_req = CreateJobRequest(
                        url=durable_rec.original_filename or f"{durable_rec.work_id}.mp4",
                        mode=durable_rec.mode,  # type: ignore[arg-type]
                        tts_provider="device",
                        general=bool(retry_params.get("general", True)),
                        extended_ad=bool(retry_params.get("extended_ad", False)),
                        daily_token_limit=daily_limit,
                        gemini_api_key=None,
                    )
                    _EXECUTOR.submit(
                        _run_overlay_job,
                        existing_id,
                        durable_rec.work_id,
                        retry_req,
                        is_local=True,
                        upload_dir=None,
                        byok_key=byok_key,
                        daily_token_limit=daily_limit,
                    )
                    return _public_job_view(retry_job_record)

                return _public_job_view(_durable_record_to_job_dict(durable_rec, live_ram_job=ram_existing))

            with _JOBS_LOCK:
                ram_existing = _JOBS.get(existing_id)
            return _public_job_view(_durable_record_to_job_dict(durable_rec, live_ram_job=ram_existing))

        _, p_sha = await asyncio.to_thread(
            _persist_proxy_to_storage_and_repo,
            _DURABLE_STORAGE,
            repo,
            job_id,
            local_file,
            expected_sha256=stream_sha256,
            events_sink=_LOCAL_EVENTS_SINK,
        )
        await asyncio.to_thread(
            repo.save_package_owner,
            video_id,
            caller_id,
            source_type="local",
            job_id=job_id,
        )
        ident = await asyncio.to_thread(
            _TITLE_IDENTIFIER.identify,
            identity_key=p_sha,
            original_filename=clean_original_filename,
            job_id=job_id,
            events_sink=_LOCAL_EVENTS_SINK,
        )
        await asyncio.to_thread(
            repo.update_job_state,
            job_id,
            DurableJobState.QUEUED,
            identification=ident.model_dump(mode="json"),
            identification_key=_TITLE_IDENTIFIER.cache_key(p_sha),
            progress_percent=15,
            progress_message="Proxy persistido y en cola para análisis durable...",
            events_sink=_LOCAL_EVENTS_SINK,
        )
    except HTTPException:
        shutil.rmtree(upload_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(upload_dir, ignore_errors=True)
        if created_new_durable:
            for key in _DURABLE_STORAGE.list_keys(f"jobs/{job_id}/"):
                _DURABLE_STORAGE.delete(key)
        print(f"[UPLOAD req={req_id}] error_persistencia_durable job_id={job_id} err={type(exc).__name__}")
        raise HTTPException(
            status_code=503,
            detail=f"No se pudo persistir el proxy de forma duradera antes de iniciar el trabajo: {_sanitize_error_text(str(exc))}",
        ) from exc

    await asyncio.to_thread(register_package_owner, video_id, caller_id, "local")
    req = CreateJobRequest(
        url=str(local_file),
        mode=mode,
        tts_provider="device",
        general=True,
        extended_ad=extended_ad,
        daily_token_limit=daily_limit,
        gemini_api_key=None,
    )
    with _JOBS_LOCK:
        job_record = {
            "job_id": job_id,
            "owner_id": caller_id,
            "video_id": video_id,
            "mode": mode,
            "source_type": "local",
            "status": "queued",
            "durable_state": DurableJobState.QUEUED.value,
            "cached": False,
            "progress_percent": 15,
            "progress_message": "Video local persistido. En cola para análisis durable...",
            "live_summary": "",
            "created_at": time.time(),
        }
        _JOBS[job_id] = job_record
        _UPLOAD_DIRS[job_id] = upload_dir
        _ENQUEUED_DURABLE_JOBS.add(job_id)
        active_queue = sum(1 for j in _JOBS.values() if j.get("status") in ("queued", "processing"))
    await asyncio.to_thread(upsert_job_record, job_record)

    _EXECUTOR.submit(
        _run_overlay_job,
        job_id,
        video_id,
        req,
        is_local=True,
        upload_dir=upload_dir,
        byok_key=byok_key,
        daily_token_limit=daily_limit,
    )
    total_ms = int((time.monotonic() - t_req_start) * 1000)
    print(
        f"[UPLOAD req={req_id}] ok job_id={job_id} file={safe_name} expected={expected_bytes} "
        f"received={written} recv_ms={recv_ms} val_ms={val_ms} sig={sig_info} "
        f"queue_active={active_queue} total_ms={total_ms}"
    )
    log_memory_snapshot("upload_persisted", job_id=job_id, extra={"bytes": written, "total_ms": total_ms})
    return _public_job_view(job_record)


@app.get("/jobs/{job_id}")
def get_job_status(
    job_id: str,
    request: Request,
    x_client_id: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    client_ip = _get_client_ip(request)
    allow_legacy = _env_bool("SONORA_ALLOW_LEGACY_PUBLIC_JOBS", default=False)

    if not x_client_id and not authorization and allow_legacy:
        caller_id = f"legacy_ip_{_hash_secret(client_ip)[:16]}"
        _enforce_rate_limit(client_ip, "ip:poll_job", _env_int("SONORA_POLL_LIMIT_PER_MIN", 120, 20, 600))
    else:
        caller_id = _authenticate_verified_client(x_client_id, authorization)
        _enforce_combined_rate_limit(
            client_ip=client_ip,
            caller_id=caller_id,
            bucket="poll_job",
            ip_limit_per_min=_env_int("SONORA_IP_POLL_LIMIT_PER_MIN", 120, 20, 600),
            client_limit_per_min=_env_int("SONORA_POLL_LIMIT_PER_MIN", 120, 20, 600),
        )

    if job_id.startswith("cached-"):
        vid = _safe_video_id(job_id.removeprefix("cached-"))
        if vid.startswith("local_"):
            _authorize_package_access(vid, x_client_id, authorization)
        manifest = _read_manifest(_package_dir_for_youtube(vid), video_id=vid)
        if manifest is None and vid.startswith("local_"):
            manifest = _DURABLE_STORAGE.get_json(_DURABLE_JOB_STORE.manifest_object_key(vid))
        if manifest is not None:
            return {
                "job_id": job_id,
                "video_id": vid,
                "mode": manifest.get("mode", "both"),
                "status": "completed",
                "cached": True,
                "progress_percent": 100,
                "progress_message": "Disponible desde la caché comunitaria.",
                "live_summary": (manifest.get("summary") or "").strip(),
            }
        raise HTTPException(status_code=404, detail="Trabajo no encontrado.")

    with _JOBS_LOCK:
        ram_job = _JOBS.get(job_id)
        sqlite_job = get_job_record(job_id)

    durable_rec: DurableJobRecord | None = None
    try:
        durable_rec = _effective_state_repository().get_job(job_id)
    except (CorruptStoredObjectError, IncompatibleSchemaVersionError) as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Registro durable corrupto o incompatible para el trabajo '{job_id}': {_sanitize_error_text(str(exc))}",
        ) from exc

    if durable_rec is not None:
        job = _durable_record_to_job_dict(durable_rec, live_ram_job=ram_job)
    else:
        job = ram_job or sqlite_job

    if not job:
        raise HTTPException(status_code=404, detail="Trabajo no encontrado.")
    if job.get("owner_id") != caller_id:
        raise HTTPException(status_code=403, detail="No tienes permiso para acceder a este trabajo.")
    return _public_job_view(job)


@app.post("/jobs/{job_id}/cancel")
def cancel_job(
    job_id: str,
    request: Request,
    x_client_id: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Cancela un trabajo pendiente o activo (requiere identidad verificada y propiedad)."""
    client_ip = _get_client_ip(request)
    caller_id = _authenticate_verified_client(x_client_id, authorization)
    _enforce_combined_rate_limit(
        client_ip=client_ip,
        caller_id=caller_id,
        bucket="cancel_job",
        ip_limit_per_min=30,
        client_limit_per_min=30,
    )

    durable_rec: DurableJobRecord | None = None
    try:
        durable_rec = _effective_state_repository().get_job(job_id)
    except (CorruptStoredObjectError, IncompatibleSchemaVersionError) as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Registro durable corrupto para el trabajo '{job_id}': {_sanitize_error_text(str(exc))}",
        ) from exc

    with _JOBS_LOCK:
        job = _JOBS.get(job_id) or get_job_record(job_id)
        if not job and durable_rec is not None:
            job = _durable_record_to_job_dict(durable_rec)
        if not job:
            raise HTTPException(status_code=404, detail="Trabajo no encontrado.")
        if job.get("owner_id") != caller_id:
            raise HTTPException(status_code=403, detail="No tienes permiso para cancelar este trabajo.")

        current_status = job.get("status")
        if current_status in ("completed", "failed", "cancelled") and (
            durable_rec is None or durable_rec.state in (DurableJobState.COMPLETED, DurableJobState.FAILED, DurableJobState.CANCELLED)
        ):
            return _public_job_view(job)

        _CANCELLED_JOBS.add(job_id)
        _ENQUEUED_DURABLE_JOBS.discard(job_id)
        proc = _ACTIVE_PROCS.get(job_id)
        upload_dir = _UPLOAD_DIRS.pop(job_id, None)
        job_dir = JOBS_WORK_ROOT / f"{job['video_id']}_{job.get('mode', 'both')}"
        job["status"] = "cancelled"
        job["progress_message"] = "Trabajo cancelado por el usuario."
        if durable_rec is not None:
            job["durable_state"] = DurableJobState.CANCELLED.value
        _JOBS[job_id] = job
        upsert_job_record(job)

    if durable_rec is not None and durable_rec.state not in (DurableJobState.COMPLETED, DurableJobState.CANCELLED):
        try:
            _effective_state_repository().cancel_job(job_id, owner_id=caller_id)
        except (OptimisticLockError, InvalidStateTransitionError, PermissionError, KeyError):
            pass

    if proc is not None:
        _terminate_process_tree(proc)
    if upload_dir is not None:
        shutil.rmtree(upload_dir, ignore_errors=True)
    if job.get("source_type") == "local":
        shutil.rmtree(job_dir, ignore_errors=True)

    return _public_job_view(job)
