"""Backend ligero (FastAPI) con caché comunitaria de pistas .opus + manifest.json y candados de capa gratuita."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from src.cloud_cache import restore_manifest_from_r2, sync_manifest_to_r2
from src.gemini_quota import (
    GeminiQuotaLimitError,
    check_gemini_quota_before_call,
    get_daily_gemini_usage,
)
from src.google_tts_engine import get_monthly_google_usage
from src.overlay_exporter import extract_youtube_video_id

PROJECT_ROOT = Path(__file__).resolve().parent
CACHE_ROOT = PROJECT_ROOT / "cache_overlays" / "youtube"
JOBS_WORK_ROOT = PROJECT_ROOT / "work" / "server_jobs"
CACHE_ROOT.mkdir(parents=True, exist_ok=True)
JOBS_WORK_ROOT.mkdir(parents=True, exist_ok=True)

app = FastAPI(
    title="AudioDub AD Backend (Fase 1)",
    version="0.1.0",
    description="Caché comunitaria de audiodescripción/doblaje sincronizable (.opus + manifest.json) sin redistribuir video.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# 1 worker concurrente para respetar límites RPM de la capa gratuita de Gemini/TTS
_EXECUTOR = ThreadPoolExecutor(max_workers=1)
_JOBS_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}


class CreateJobRequest(BaseModel):
    url: str = Field(..., description="Enlace de YouTube (youtube.com o youtu.be).")
    mode: Literal["dub", "ad", "both"] = "both"
    tts_provider: Literal["device", "auto", "edge", "google", "azure"] = "device"
    general: bool = True
    gemini_api_key: str | None = Field(
        default=None,
        description="Clave gratuita opcional BYOK (solo se usa en memoria, nunca se guarda).",
    )


def _safe_video_id(video_id: str) -> str:
    cleaned = video_id.strip()
    if not cleaned or any(ch in cleaned for ch in ("/", "\\", "..")) or len(cleaned) > 64:
        raise HTTPException(status_code=400, detail="video_id inválido.")
    return cleaned


def _package_dir_for_youtube(video_id: str) -> Path:
    return CACHE_ROOT / _safe_video_id(video_id)


def _read_manifest(pkg_dir: Path, video_id: str | None = None) -> dict[str, Any] | None:
    manifest_path = pkg_dir / "manifest.json"
    if not manifest_path.exists() and video_id:
        restore_manifest_from_r2(video_id, pkg_dir)
    if not manifest_path.exists():
        return None
    try:
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _update_job(job_id: str, **updates: Any) -> None:
    with _JOBS_LOCK:
        if job_id in _JOBS:
            _JOBS[job_id].update(updates)


def _estimate_progress_from_line(line: str, current_pct: int) -> tuple[int, str | None]:
    """Convierte las salidas de progreso de main.py en porcentaje 0-100 y mensaje claro para TalkBack."""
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
        # Extraer porcentaje real de yt-dlp (mapeado a 10% - 30%)
        import re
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
        import re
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


def _run_overlay_job(job_id: str, video_id: str, req: CreateJobRequest) -> None:
    # Carpeta determinista por (video_id, mode) para REANUDAR desde el último bloque completado si hay 503
    job_dir = JOBS_WORK_ROOT / f"{video_id}_{req.mode}"
    job_dir.mkdir(parents=True, exist_ok=True)
    target_cache_dir = _package_dir_for_youtube(video_id)

    try:
        pct = 5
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
        if req.gemini_api_key and req.gemini_api_key.strip():
            env["GEMINI_API_KEY"] = req.gemini_api_key.strip()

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
            "--source-url",
            req.url.strip(),
        ]
        if req.general:
            cmd.append("--general")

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
        tail_lines: list[str] = []
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            clean_line = raw_line.strip()
            if clean_line:
                if clean_line.startswith("[SUMMARY_CHUNK] "):
                    chunk_summary = clean_line.removeprefix("[SUMMARY_CHUNK] ").strip()
                    if chunk_summary:
                        live_summaries.append(chunk_summary)
                        _update_job(job_id, live_summary=" ".join(live_summaries))
                    continue
                tail_lines.append(clean_line)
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

        if returncode != 0:
            # Conservar checkpoints JSON de bloques ya terminados para reanudar sin repetir tokens
            err_tail = "\n".join(tail_lines[-5:]) or "Error desconocido"
            _update_job(
                job_id,
                status="failed",
                progress_percent=pct,
                progress_message=f"Error temporal (progreso guardado para reanudar): {err_tail[-320:]}",
            )
            return

        # Solo al terminar con éxito borramos la carpeta de trabajo y cualquier video temporal
        shutil.rmtree(job_dir, ignore_errors=True)

        if not (target_cache_dir / "manifest.json").exists():
            _update_job(
                job_id,
                status="failed",
                progress_percent=pct,
                progress_message="El proceso terminó sin generar manifest.json.",
            )
            return

        sync_manifest_to_r2(video_id, target_cache_dir / "manifest.json")

        _update_job(
            job_id,
            status="completed",
            progress_percent=100,
            progress_message="¡Listo! Pista guardada en caché comunitaria.",
            completed_at=time.time(),
        )
    except Exception as exc:
        _update_job(
            job_id,
            status="failed",
            progress_message=f"Error interno (progreso guardado para reanudar): {exc}",
        )


@app.get("/health")
def health() -> dict[str, Any]:
    gemini_usage = get_daily_gemini_usage()
    tts_chars, tts_reqs, tts_limit = get_monthly_google_usage()
    cached_count = sum(1 for d in CACHE_ROOT.iterdir() if d.is_dir() and (d / "manifest.json").exists())
    return {
        "status": "ok",
        "cached_packages": cached_count,
        "gemini_daily": gemini_usage,
        "google_tts_monthly": {
            "chars": tts_chars,
            "requests": tts_reqs,
            "limit": tts_limit,
        },
    }


@app.get("/catalog")
def list_catalog() -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for pkg_dir in sorted(CACHE_ROOT.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not pkg_dir.is_dir():
            continue
        manifest = _read_manifest(pkg_dir)
        if not manifest:
            continue
        total_bytes = sum(f.stat().st_size for f in pkg_dir.iterdir() if f.is_file())
        items.append(
            {
                "video_id": manifest.get("video_id", pkg_dir.name),
                "title": manifest.get("title", pkg_dir.name),
                "summary": manifest.get("summary", ""),
                "source_type": manifest.get("source_type", "youtube"),
                "duration_sec": manifest.get("duration_sec", 0.0),
                "mode": manifest.get("mode", "both"),
                "tracks": list((manifest.get("tracks") or {}).keys()),
                "total_size_bytes": total_bytes,
                "created_at": manifest.get("created_at"),
            }
        )
    return {"count": len(items), "items": items}


@app.get("/tracks/youtube/{video_id}")
def get_youtube_track(video_id: str) -> dict[str, Any]:
    pkg_dir = _package_dir_for_youtube(video_id)
    manifest = _read_manifest(pkg_dir, video_id=video_id)
    if manifest is None:
        raise HTTPException(
            status_code=404,
            detail="Este video aún no está en la caché comunitaria. Puedes solicitar su generación gratuita.",
        )

    files: dict[str, str] = {}
    for track_key, info in (manifest.get("tracks") or {}).items():
        fname = info.get("file")
        if fname and (pkg_dir / fname).exists():
            files[track_key] = f"/tracks/youtube/{video_id}/files/{fname}"

    return {
        "cached": True,
        "video_id": video_id,
        "manifest_url": f"/tracks/youtube/{video_id}/files/manifest.json",
        "track_urls": files,
        "manifest": manifest,
    }


@app.get("/tracks/youtube/{video_id}/files/{filename}")
def download_track_file(video_id: str, filename: str) -> FileResponse:
    pkg_dir = _package_dir_for_youtube(video_id)
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Nombre de archivo inválido.")
    target = (pkg_dir / filename).resolve()
    if not target.is_file() or target.parent != pkg_dir.resolve():
        raise HTTPException(status_code=404, detail="Archivo no encontrado.")
    return FileResponse(path=str(target), filename=filename)


@app.post("/jobs")
def create_job(req: CreateJobRequest) -> dict[str, Any]:
    video_id = extract_youtube_video_id(req.url)
    if not video_id:
        raise HTTPException(
            status_code=400,
            detail="Por ahora la Fase 1 solo acepta enlaces válidos de YouTube (youtube.com o youtu.be).",
        )

    # 1. Caché comunitaria: reutilizar si ya existe Y cubre el modo solicitado
    # (ej. si el caché tiene solo 'ad' pero ahora piden 'both', volver a procesar para incluir doblaje)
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
                "status": "completed",
                "cached": True,
                "progress_percent": 100,
                "progress_message": "Disponible al instante desde la caché comunitaria (0 tokens consumidos).",
                "live_summary": (cached_manifest.get("summary") or "").strip(),
            }

    # 2. Verificar candado diario gratuito de Gemini antes de encolar (si no usa clave BYOK)
    if not (req.gemini_api_key and req.gemini_api_key.strip()):
        try:
            check_gemini_quota_before_call()
        except GeminiQuotaLimitError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc

    # 3. Evitar trabajos duplicados simultáneos para el mismo video
    with _JOBS_LOCK:
        for existing in _JOBS.values():
            if existing["video_id"] == video_id and existing["status"] in ("queued", "processing"):
                return existing

        job_id = uuid.uuid4().hex[:12]
        job_record = {
            "job_id": job_id,
            "video_id": video_id,
            "status": "queued",
            "cached": False,
            "progress_percent": 2,
            "progress_message": "En cola para análisis gratuito...",
            "live_summary": "",
            "created_at": time.time(),
        }
        _JOBS[job_id] = job_record

    _EXECUTOR.submit(_run_overlay_job, job_id, video_id, req)
    return job_record


@app.post("/jobs/upload")
async def create_local_upload_job(
    request: Request,
    filename: str = "video_local.mp4",
    mode: Literal["dub", "ad", "both"] = "both",
    gemini_api_key: str | None = None,
) -> dict[str, Any]:
    """Recibe un video local por streaming binario (sin depender de python-multipart), lo analiza y lo borra."""
    if not (gemini_api_key and gemini_api_key.strip()):
        try:
            check_gemini_quota_before_call()
        except GeminiQuotaLimitError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc

    job_id = uuid.uuid4().hex[:12]
    safe_stem = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in Path(filename).stem)[:40] or "local_video"
    video_id = f"local_{safe_stem}_{job_id[:6]}"
    job_dir = JOBS_WORK_ROOT / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    local_file = job_dir / f"{safe_stem}.mp4"

    with local_file.open("wb") as f:
        async for chunk in request.stream():
            if chunk:
                f.write(chunk)

    if not local_file.exists() or local_file.stat().st_size < 1000:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(status_code=400, detail="El archivo de video recibido está vacío o es demasiado pequeño.")

    req = CreateJobRequest(
        url=str(local_file),
        mode=mode,
        tts_provider="device",
        general=True,
        gemini_api_key=gemini_api_key,
    )
    with _JOBS_LOCK:
        job_record = {
            "job_id": job_id,
            "video_id": video_id,
            "status": "queued",
            "cached": False,
            "progress_percent": 15,
            "progress_message": "Video local recibido. En cola para análisis gratuito...",
            "created_at": time.time(),
        }
        _JOBS[job_id] = job_record

    _EXECUTOR.submit(_run_overlay_job, job_id, video_id, req)
    return job_record


@app.get("/jobs/{job_id}")
def get_job_status(job_id: str) -> dict[str, Any]:
    if job_id.startswith("cached-"):
        vid = job_id.removeprefix("cached-")
        if _read_manifest(_package_dir_for_youtube(vid)) is not None:
            return {
                "job_id": job_id,
                "video_id": vid,
                "status": "completed",
                "cached": True,
                "progress_percent": 100,
                "progress_message": "Disponible desde caché comunitaria.",
            }
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Trabajo no encontrado.")
        return dict(job)
