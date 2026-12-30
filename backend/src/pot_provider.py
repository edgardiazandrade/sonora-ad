"""Integración y diagnóstico del proveedor HTTP de PO Tokens (bgutil-ytdlp-pot-provider)."""

from __future__ import annotations

import os
import threading
import time
from typing import Any

import requests

_DEFAULT_POT_URL = "http://127.0.0.1:4416"
_HEALTH_CACHE_TTL_SEC = 10.0

_HEALTH_LOCK = threading.Lock()
_HEALTH_CACHE: tuple[float, dict[str, Any]] | None = None


def get_pot_provider_url() -> str:
    return (os.getenv("POT_PROVIDER_URL") or _DEFAULT_POT_URL).strip().rstrip("/")


def is_pot_provider_enabled() -> bool:
    raw = (os.getenv("POT_PROVIDER_ENABLED") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _get_health_timeout_sec() -> float:
    try:
        return max(0.5, min(10.0, float(os.getenv("POT_PROVIDER_HEALTH_TIMEOUT_SEC", "2.5"))))
    except ValueError:
        return 2.5


def check_pot_provider_health(force: bool = False) -> dict[str, Any]:
    """Consulta GET /ping del proveedor HTTP de bgutil con caché corta y timeout acotado."""
    global _HEALTH_CACHE

    url = get_pot_provider_url()
    if not is_pot_provider_enabled():
        return {
            "enabled": False,
            "url": url,
            "status": "disabled",
            "latency_ms": None,
            "version": None,
            "error": None,
        }

    now = time.monotonic()
    if not force:
        with _HEALTH_LOCK:
            if _HEALTH_CACHE is not None and (now - _HEALTH_CACHE[0]) < _HEALTH_CACHE_TTL_SEC:
                return dict(_HEALTH_CACHE[1])

    timeout = _get_health_timeout_sec()
    t0 = time.perf_counter()
    result: dict[str, Any]
    try:
        resp = requests.get(f"{url}/ping", timeout=timeout)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if 200 <= resp.status_code < 300:
            version: str | None = None
            try:
                data = resp.json()
                if isinstance(data, dict):
                    version = str(data.get("version") or "") or None
            except Exception:
                pass
            result = {
                "enabled": True,
                "url": url,
                "status": "ok",
                "latency_ms": latency_ms,
                "version": version,
                "error": None,
            }
        else:
            result = {
                "enabled": True,
                "url": url,
                "status": "unreachable",
                "latency_ms": latency_ms,
                "version": None,
                "error": f"HTTP {resp.status_code}",
            }
    except Exception as exc:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        result = {
            "enabled": True,
            "url": url,
            "status": "unreachable",
            "latency_ms": latency_ms,
            "version": None,
            "error": f"{type(exc).__name__}: {exc}",
        }

    with _HEALTH_LOCK:
        _HEALTH_CACHE = (now, dict(result))
    return result


def get_ytdlp_pot_args(force_health: bool = False) -> tuple[list[str], dict[str, Any]]:
    """
    Devuelve argumentos de yt-dlp para comunicarse con bgutil HTTP server.
    Si el proveedor no responde, devuelve lista vacía para degradar de forma controlada.
    """
    health = check_pot_provider_health(force=force_health)
    if health["status"] == "ok":
        url = health["url"]
        return ["--extractor-args", f"youtubepot-bgutilhttp:base_url={url}"], health

    if health["status"] == "unreachable":
        log_ytdlp_diagnostic(
            context="pot_health",
            category="provider_unreachable",
            detail=f"Proveedor PO Token no responde en {health['url']} ({health['error']}). Continuando en modo degradado.",
            pot_health=health,
        )
    return [], health


def classify_ytdlp_error(raw_output: str) -> tuple[str, str, bool]:
    """
    Clasifica errores de yt-dlp en (categoría, mensaje_claro, es_reintentable).
    No reintenta videos con restricciones de acceso reales (privados, edad, DRM, geobloqueo).
    """
    low = (raw_output or "").lower()

    # 1. Restricciones propias del video o derechos de acceso (NO reintentar)
    restricted_markers = (
        "private video",
        "video unavailable",
        "this video is unavailable",
        "this video is private",
        "members-only",
        "join this channel",
        "sign in to confirm your age",
        "age-restricted",
        "not available in your country",
        "blocked it in your country",
        "copyright",
        "drm",
        "premiere",
        "live event will begin",
    )
    if any(m in low for m in restricted_markers):
        return (
            "video_restricted",
            "El video tiene restricciones de acceso, disponibilidad, edad, región o DRM y no puede procesarse.",
            False,
        )

    # 2. Fallo del proveedor PO Token (bgutil)
    pot_markers = (
        "bgutil",
        "po token",
        "pot provider",
        "127.0.0.1:4416",
        "bgutil-provider:4416",
    )
    if any(m in low for m in pot_markers) and any(
        err in low for err in ("refused", "timeout", "unreachable", "failed", "error")
    ):
        return (
            "provider_unreachable",
            "El proveedor interno de PO Tokens no respondió a tiempo.",
            True,
        )

    # 3. Verificación antibot de YouTube
    bot_markers = (
        "confirm you're not a bot",
        "confirm you’re not a bot",
        "not a bot",
        "how-do-i-pass-cookies-to-yt-dlp",
        "use --cookies",
    )
    if any(m in low for m in bot_markers):
        return (
            "bot_check",
            "YouTube aplicó una verificación antibot temporal sobre la IP del servidor.",
            False,
        )

    # 4. Error HTTP 403 Forbidden
    if "http error 403" in low or "403: forbidden" in low or " 403 " in low:
        return (
            "http_403",
            "YouTube devolvió HTTP 403 Forbidden al solicitar el flujo multimedia.",
            True,
        )

    # 5. Timeout de red / subproceso
    if "timed out" in low or "timeoutexpired" in low or "read timeout" in low:
        return (
            "network_timeout",
            "Se agotó el tiempo de espera al consultar YouTube.",
            True,
        )

    return (
        "unknown",
        "No se pudo obtener el flujo de YouTube.",
        True,
    )


def log_ytdlp_diagnostic(
    context: str,
    category: str,
    detail: str,
    pot_health: dict[str, Any] | None = None,
) -> None:
    """Imprime un registro estructurado de diagnóstico sin exponer credenciales."""
    pot_status = pot_health.get("status", "unknown") if pot_health else "unknown"
    pot_ms = pot_health.get("latency_ms") if pot_health else None
    ms_str = f"{pot_ms}ms" if pot_ms is not None else "n/a"
    clean_detail = " ".join((detail or "").split())[:320]
    print(
        f"[YT-DIAG] ctx={context} category={category} pot_status={pot_status} "
        f"pot_latency={ms_str} detail={clean_detail}"
    )
