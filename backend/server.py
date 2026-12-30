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
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, Header, HTTPException, Request, Response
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
from src.media_validator import validate_upload_metadata, validate_uploaded_file_signature
from src.overlay_exporter import extract_youtube_video_id
from src.pot_provider import check_pot_provider_health
from src.state_store import (
    create_client_credential,
    get_client_credential,
    get_job_record,
    get_package_owner,
    mark_interrupted_jobs_on_startup,
    register_package_owner,
    revoke_client_credential,
    touch_client_last_seen,
    upsert_job_record,
)

PROJECT_ROOT = Path(__file__).resolve().parent
CACHE_ROOT = PROJECT_ROOT / "cache_overlays" / "youtube"
JOBS_WORK_ROOT = PROJECT_ROOT / "work" / "server_jobs"
CACHE_ROOT.mkdir(parents=True, exist_ok=True)
JOBS_WORK_ROOT.mkdir(parents=True, exist_ok=True)

app = FastAPI(
    title="Sonora AD Backend",
    version="0.2.0",
    description="Backend seguro de audiodescripción/doblaje sincronizable (manifest.json + caché comunitaria).",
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


@app.on_event("startup")
def _on_startup() -> None:
    _cleanup_abandoned_uploads()
    interrupted = mark_interrupted_jobs_on_startup()
    if interrupted:
        print(f"[STARTUP] {interrupted} trabajos previos marcados como interrumpidos tras reinicio.")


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
    return {
        "job_id": job["job_id"],
        "video_id": job["video_id"],
        "mode": job.get("mode", "both"),
        "status": job["status"],
        "cached": bool(job.get("cached", False)),
        "progress_percent": int(job.get("progress_percent", 0)),
        "progress_message": str(job.get("progress_message", "")),
        "live_summary": str(job.get("live_summary", "")),
    }


class CreateJobRequest(BaseModel):
    url: str = Field(..., description="Enlace de YouTube (youtube.com o youtu.be).")
    mode: Literal["dub", "ad", "both"] = "both"
    tts_provider: Literal["device", "auto", "edge", "google", "azure"] = "device"
    general: bool = True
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
            sync_manifest_to_r2(video_id, target_cache_dir / "manifest.json")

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
def list_catalog(request: Request) -> dict[str, Any]:
    client_ip = _get_client_ip(request)
    _enforce_rate_limit(client_ip, "ip:catalog", _env_int("SONORA_IP_CATALOG_LIMIT_PER_MIN", 60, 10, 600))
    items: list[dict[str, Any]] = []
    for pkg_dir in sorted(CACHE_ROOT.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not pkg_dir.is_dir() or pkg_dir.name.startswith("local_"):
            continue
        manifest = _read_manifest(pkg_dir)
        if not manifest or manifest.get("source_type") == "local":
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


def _authorize_package_access(
    video_id: str,
    x_client_id: str | None,
    authorization: str | None,
) -> None:
    """Impide acceso cruzado a paquetes de videos locales privados entre distintos usuarios."""
    if video_id.startswith("local_"):
        caller_id = _authenticate_verified_client(x_client_id, authorization)
        owner = get_package_owner(video_id)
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

    await asyncio.to_thread(register_package_owner, video_id, caller_id, "local")
    req = CreateJobRequest(
        url=str(local_file),
        mode=mode,
        tts_provider="device",
        general=True,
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
            "cached": False,
            "progress_percent": 15,
            "progress_message": "Video local recibido. En cola para análisis gratuito...",
            "live_summary": "",
            "created_at": time.time(),
        }
        _JOBS[job_id] = job_record
        _UPLOAD_DIRS[job_id] = upload_dir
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
            owner = get_package_owner(vid)
            if owner != caller_id:
                raise HTTPException(status_code=403, detail="No tienes permiso para acceder a este trabajo.")
        manifest = _read_manifest(_package_dir_for_youtube(vid), video_id=vid)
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
        job = _JOBS.get(job_id) or get_job_record(job_id)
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

    with _JOBS_LOCK:
        job = _JOBS.get(job_id) or get_job_record(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Trabajo no encontrado.")
        if job.get("owner_id") != caller_id:
            raise HTTPException(status_code=403, detail="No tienes permiso para cancelar este trabajo.")

        current_status = job.get("status")
        if current_status in ("completed", "failed", "cancelled"):
            return _public_job_view(job)

        _CANCELLED_JOBS.add(job_id)
        proc = _ACTIVE_PROCS.get(job_id)
        upload_dir = _UPLOAD_DIRS.pop(job_id, None)
        job_dir = JOBS_WORK_ROOT / f"{job['video_id']}_{job.get('mode', 'both')}"
        job["status"] = "cancelled"
        job["progress_message"] = "Trabajo cancelado por el usuario."
        _JOBS[job_id] = job
        upsert_job_record(job)

    if proc is not None:
        _terminate_process_tree(proc)
    if upload_dir is not None:
        shutil.rmtree(upload_dir, ignore_errors=True)
    if job.get("source_type") == "local":
        shutil.rmtree(job_dir, ignore_errors=True)

    return _public_job_view(job)
