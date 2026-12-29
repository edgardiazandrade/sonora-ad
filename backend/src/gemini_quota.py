"""Candado diario anti-cobros para Gemini API (SQLite WAL transaccional + respaldo opcional R2)."""

from __future__ import annotations

import datetime as dt
import hashlib
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from src.state_store import atomic_increment_quota, read_quota_entry

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_DAILY_MAX_TOKENS = 800_000
DEFAULT_DAILY_MAX_REQUESTS = 200


class GeminiQuotaLimitError(RuntimeError):
    """Se lanza antes de llamar a Gemini si se alcanzó el tope diario seguro."""


def _active_quota_scope() -> str:
    """Separa el conteo BYOK (clave propia) de la cuota compartida del servidor."""
    if (os.getenv("GEMINI_BYOK_MODE") or "").strip().lower() in {"1", "true", "yes"}:
        key = (os.getenv("GEMINI_API_KEY") or "").strip()
        if key:
            digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
            return f"byok:{digest}"
    return "server"


def get_gemini_quota_limits(max_tokens_override: int | None = None) -> tuple[int, int]:
    """Devuelve (max_tokens_diarios, max_solicitudes_diarias) respetando el tope del servidor y de Android."""
    load_dotenv(PROJECT_ROOT / ".env")
    raw_tokens = (os.getenv("GEMINI_DAILY_MAX_TOKENS") or "").strip()
    raw_reqs = (os.getenv("GEMINI_DAILY_MAX_REQUESTS") or "").strip()
    raw_effective = (os.getenv("GEMINI_EFFECTIVE_MAX_TOKENS") or "").strip()

    try:
        server_max_tokens = int(raw_tokens) if raw_tokens else DEFAULT_DAILY_MAX_TOKENS
    except ValueError:
        server_max_tokens = DEFAULT_DAILY_MAX_TOKENS

    try:
        max_reqs = int(raw_reqs) if raw_reqs else DEFAULT_DAILY_MAX_REQUESTS
    except ValueError:
        max_reqs = DEFAULT_DAILY_MAX_REQUESTS

    is_byok = _active_quota_scope().startswith("byok:")
    effective_tokens = server_max_tokens

    # Aplicar override desde parámetro o variable de entorno del job (configurado en Android)
    candidate_override = max_tokens_override
    if candidate_override is None and raw_effective:
        try:
            candidate_override = int(raw_effective)
        except ValueError:
            candidate_override = None

    if candidate_override is not None and candidate_override > 0:
        if is_byok:
            effective_tokens = max(10_000, min(2_000_000, candidate_override))
        else:
            # Con la clave del servidor, el usuario solo puede bajar el límite (nunca subirlo sobre el tope del servidor)
            effective_tokens = max(10_000, min(server_max_tokens, candidate_override))

    return max(10_000, effective_tokens), max(1, max_reqs)


def _today_key() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


def get_daily_gemini_usage(
    scope: str | None = None,
    max_tokens_override: int | None = None,
) -> dict[str, int]:
    """Devuelve el consumo real acumulado del día actual junto con los límites configurados."""
    eff_scope = scope or _active_quota_scope()
    max_tokens, max_reqs = get_gemini_quota_limits(max_tokens_override=max_tokens_override)
    entry = read_quota_entry(_today_key(), eff_scope)
    return {
        "requests": int(entry.get("requests", 0)),
        "prompt_tokens": int(entry.get("prompt_tokens", 0)),
        "output_tokens": int(entry.get("output_tokens", 0)),
        "total_tokens": int(entry.get("total_tokens", 0)),
        "max_tokens": max_tokens,
        "max_requests": max_reqs,
    }


def check_gemini_quota_before_call(
    estimated_tokens: int = 0,
    scope: str | None = None,
    max_tokens_override: int | None = None,
) -> None:
    """Bloquea la llamada a Gemini si se alcanzó el límite diario de solicitudes o tokens."""
    usage = get_daily_gemini_usage(scope=scope, max_tokens_override=max_tokens_override)
    if usage["requests"] >= usage["max_requests"]:
        raise GeminiQuotaLimitError(
            f"CANDADO GEMINI ACTIVADO: alcanzaste {usage['requests']}/{usage['max_requests']} "
            "solicitudes diarias. Proceso detenido para mantener el uso dentro de la capa gratuita."
        )
    if usage["total_tokens"] + max(0, estimated_tokens) >= usage["max_tokens"]:
        raise GeminiQuotaLimitError(
            f"CANDADO GEMINI ACTIVADO: llevas {usage['total_tokens']:,}/{usage['max_tokens']:,} "
            "tokens hoy. Proceso detenido para evitar sobrepasar tu límite configurado."
        )


def record_gemini_usage(
    prompt_tokens: int,
    output_tokens: int,
    total_tokens: int,
    model: str = "",
    scope: str | None = None,
) -> dict[str, int]:
    """Registra atómicamente el consumo real reportado por `response.usage_metadata`."""
    eff_scope = scope or _active_quota_scope()
    atomic_increment_quota(
        day=_today_key(),
        scope=eff_scope,
        prompt_tokens=prompt_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        model=model,
    )
    return get_daily_gemini_usage(scope=eff_scope)
