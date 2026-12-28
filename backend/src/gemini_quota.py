"""Candado diario anti-cobros para Gemini API (capa gratuita de Google AI Studio)."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
GEMINI_USAGE_FILE = PROJECT_ROOT / "work" / "gemini_usage.json"

# Límites seguros por defecto pensados para la capa gratuita de Google AI Studio.
# El usuario puede ajustarlos en .env según su cuota o presupuesto.
DEFAULT_DAILY_MAX_TOKENS = 800_000
DEFAULT_DAILY_MAX_REQUESTS = 200


class GeminiQuotaLimitError(RuntimeError):
    """Se lanza antes de llamar a Gemini si se alcanzó el tope diario seguro."""


def get_gemini_quota_limits() -> tuple[int, int]:
    """Devuelve (max_tokens_diarios, max_solicitudes_diarias)."""
    load_dotenv(PROJECT_ROOT / ".env")
    raw_tokens = (os.getenv("GEMINI_DAILY_MAX_TOKENS") or "").strip()
    raw_reqs = (os.getenv("GEMINI_DAILY_MAX_REQUESTS") or "").strip()

    try:
        max_tokens = int(raw_tokens) if raw_tokens else DEFAULT_DAILY_MAX_TOKENS
    except ValueError:
        max_tokens = DEFAULT_DAILY_MAX_TOKENS

    try:
        max_reqs = int(raw_reqs) if raw_reqs else DEFAULT_DAILY_MAX_REQUESTS
    except ValueError:
        max_reqs = DEFAULT_DAILY_MAX_REQUESTS

    return max(10_000, max_tokens), max(1, max_reqs)


def _today_key() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d")


def _load_usage() -> dict[str, dict[str, Any]]:
    if not GEMINI_USAGE_FILE.exists():
        return {}
    try:
        data = json.loads(GEMINI_USAGE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _save_usage(data: dict[str, dict[str, Any]]) -> None:
    GEMINI_USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
    GEMINI_USAGE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def get_daily_gemini_usage() -> dict[str, int]:
    """Devuelve el consumo real acumulado del día actual junto con los límites configurados."""
    max_tokens, max_reqs = get_gemini_quota_limits()
    data = _load_usage()
    entry = data.get(_today_key(), {})
    return {
        "requests": int(entry.get("requests", 0)),
        "prompt_tokens": int(entry.get("prompt_tokens", 0)),
        "output_tokens": int(entry.get("output_tokens", 0)),
        "total_tokens": int(entry.get("total_tokens", 0)),
        "max_tokens": max_tokens,
        "max_requests": max_reqs,
    }


def check_gemini_quota_before_call(estimated_tokens: int = 0) -> None:
    """Bloquea la llamada a Gemini si se alcanzó el límite diario de solicitudes o tokens."""
    usage = get_daily_gemini_usage()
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
) -> dict[str, int]:
    """Registra el consumo real reportado por `response.usage_metadata`."""
    data = _load_usage()
    day = _today_key()
    entry = data.get(
        day,
        {
            "requests": 0,
            "prompt_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "models": {},
        },
    )
    real_total = total_tokens if total_tokens > 0 else (prompt_tokens + output_tokens)
    entry["requests"] = int(entry.get("requests", 0)) + 1
    entry["prompt_tokens"] = int(entry.get("prompt_tokens", 0)) + max(0, prompt_tokens)
    entry["output_tokens"] = int(entry.get("output_tokens", 0)) + max(0, output_tokens)
    entry["total_tokens"] = int(entry.get("total_tokens", 0)) + max(0, real_total)
    if model:
        models_map = entry.get("models")
        if not isinstance(models_map, dict):
            models_map = {}
        models_map[model] = int(models_map.get(model, 0)) + 1
        entry["models"] = models_map
    data[day] = entry
    _save_usage(data)
    return get_daily_gemini_usage()
