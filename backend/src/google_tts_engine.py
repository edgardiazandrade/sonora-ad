"""Motor Google Cloud Text-to-Speech (Chirp 3: HD, es-US) con límites oficiales y candado mensual anti-cobros."""

from __future__ import annotations

import base64
import datetime as dt
import json
import os
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
USAGE_FILE = PROJECT_ROOT / "work" / "google_tts_usage.json"

GOOGLE_TTS_URL = "https://texttospeech.googleapis.com/v1/text:synthesize"

# Límites oficiales de Google Cloud Text-to-Speech para Chirp 3: HD:
# - Total de bytes por solicitud: 5,000 bytes (dejamos margen seguro de 4,500 bytes UTF-8)
# - Chirp3RequestsPerMinutePerProject: 200 RPM (espaciado mínimo 0.35 s -> <= 171 RPM)
# - Cupo gratuito mensual Chirp 3: HD: 1,000,000 caracteres/mes (candado seguro por defecto: 950,000)
MAX_UTF8_BYTES_PER_REQUEST = 4500
MIN_REQUEST_INTERVAL_SEC = 0.35
DEFAULT_MONTHLY_SAFE_LIMIT = 950_000
OFFICIAL_FREE_MONTHLY_LIMIT = 1_000_000

_LAST_REQ_TS: float = 0.0

# Velocidad de habla: NUNCA menor a 1.0x (evita que la voz suene lenta o rara).
# Solo se acelera ligeramente (>= 1.0) cuando aporta ritmo o se requiere ajustar a un hueco.
_EMOTION_SPEAKING_RATE: dict[str, float] = {
    "neutral": 1.00,
    "cheerful": 1.04,
    "excited": 1.05,
    "sad": 1.00,
    "angry": 1.05,
    "whispering": 1.00,
}

_OFFICIAL_CHIRP3_VOICES: set[str] = {
    # Femeninas (14)
    "Achernar", "Aoede", "Autonoe", "Callirrhoe", "Despina", "Erinome", "Gacrux",
    "Kore", "Laomedeia", "Leda", "Pulcherrima", "Sulafat", "Vindemiatrix", "Zephyr",
    # Masculinas (16)
    "Achird", "Algenib", "Algieba", "Alnilam", "Charon", "Enceladus", "Fenrir",
    "Iapetus", "Orus", "Puck", "Rasalgethi", "Sadachbia", "Sadaltager", "Schedar",
    "Umbriel", "Zubenelgenubi",
}

_SPANISH_TO_OFFICIAL_STAR: dict[str, str] = {
    "caronte": "Charon",
    "encélado": "Enceladus",
    "encelado": "Enceladus",
    "jápeto": "Iapetus",
    "japeto": "Iapetus",
}


class GoogleTTSQuotaLimitError(RuntimeError):
    """Se lanza al alcanzar el candado mensual seguro o error fatal de credenciales."""


def get_google_tts_config() -> tuple[str | None, int]:
    """Devuelve (GOOGLE_TTS_API_KEY, límite_mensual_seguro)."""
    load_dotenv(PROJECT_ROOT / ".env")
    key = (os.getenv("GOOGLE_TTS_API_KEY") or "").strip()
    if not key or key.startswith("pega_aqui"):
        key = None
    raw_limit = (os.getenv("GOOGLE_TTS_MONTHLY_LIMIT") or "").strip()
    try:
        limit = int(raw_limit) if raw_limit else DEFAULT_MONTHLY_SAFE_LIMIT
    except ValueError:
        limit = DEFAULT_MONTHLY_SAFE_LIMIT
    limit = max(10_000, min(limit, OFFICIAL_FREE_MONTHLY_LIMIT))
    return key, limit


def _current_month_key() -> str:
    return dt.datetime.now().strftime("%Y-%m")


def _load_usage() -> dict[str, dict[str, int]]:
    if not USAGE_FILE.exists():
        return {}
    try:
        data = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _save_usage(data: dict[str, dict[str, int]]) -> None:
    USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
    USAGE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def get_monthly_google_usage() -> tuple[int, int, int]:
    """Devuelve (caracteres_usados_mes, solicitudes_mes, límite_seguro)."""
    _, limit = get_google_tts_config()
    data = _load_usage()
    month = _current_month_key()
    entry = data.get(month, {})
    return int(entry.get("chars", 0)), int(entry.get("requests", 0)), limit


def _record_google_usage(chars_count: int) -> None:
    data = _load_usage()
    month = _current_month_key()
    entry = data.get(month, {"chars": 0, "requests": 0})
    entry["chars"] = int(entry.get("chars", 0)) + chars_count
    entry["requests"] = int(entry.get("requests", 0)) + 1
    data[month] = entry
    _save_usage(data)


def pick_google_chirp3_voice(voice_hint: str, seg_type: str) -> str:
    """Fija AD a Algenib (grave) y usa directamente Chirp 3: HD válida o mapea desde Azure es-MX."""
    if seg_type == "ad":
        return "es-US-Chirp3-HD-Algenib"

    raw = (voice_hint or "").strip()
    if raw.startswith(("es-US-Chirp3-HD-", "es-ES-Chirp3-HD-")):
        prefix, star = raw.rsplit("-", 1)
        fixed_star = _SPANISH_TO_OFFICIAL_STAR.get(star.lower(), star)
        # Normalizar capitalización contra el catálogo oficial (evitando que un personaje use Algenib de AD)
        for official in _OFFICIAL_CHIRP3_VOICES:
            if official.lower() == fixed_star.lower():
                if official == "Algenib":
                    return f"{prefix}-Orus"
                return f"{prefix}-{official}"

    v = raw.lower()
    # Voces masculinas (mapeo automático si voces.json viene del prompt de Azure)
    if any(h in v for h in ("jorge", "liberto")):
        return "es-US-Chirp3-HD-Puck"
    if any(h in v for h in ("luciano", "yago")):
        return "es-US-Chirp3-HD-Fenrir"
    if any(h in v for h in ("pelayo", "cecilio", "gerardo")):
        return "es-US-Chirp3-HD-Orus"

    # Voces femeninas
    if any(h in v for h in ("dalia", "larissa")):
        return "es-US-Chirp3-HD-Aoede"
    if any(h in v for h in ("renata", "candela", "nuria")):
        return "es-US-Chirp3-HD-Leda"
    if any(h in v for h in ("carlota", "marina")):
        return "es-US-Chirp3-HD-Zephyr"
    return "es-US-Chirp3-HD-Kore"


def _truncate_utf8_safe(text: str, max_bytes: int = MAX_UTF8_BYTES_PER_REQUEST) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip()


def synthesize_google_chirp3_clip(
    text: str,
    voice_hint: str,
    seg_type: str,
    emotion: str,
    out_mp3: Path,
) -> tuple[str, float]:
    """Sintetiza un clip MP3 con Google Cloud Chirp 3: HD respetando 200 RPM, 5,000 bytes y candado mensual."""
    global _LAST_REQ_TS

    api_key, monthly_limit = get_google_tts_config()
    if not api_key:
        raise GoogleTTSQuotaLimitError(
            "Falta GOOGLE_TTS_API_KEY en tu archivo .env. "
            "Configúrala primero desde Google Cloud Console (Text-to-Speech API)."
        )

    safe_text = _truncate_utf8_safe(text.strip())
    char_cost = len(safe_text)

    used_chars, _, _ = get_monthly_google_usage()
    if used_chars + char_cost > monthly_limit:
        raise GoogleTTSQuotaLimitError(
            f"CANDADO ANTI-COBROS ACTIVADO: llevas {used_chars:,} caracteres en Google Cloud Chirp 3 HD "
            f"este mes (límite seguro: {monthly_limit:,} / 1,000,000 gratis). "
            "Proceso detenido para evitar cargos automáticos."
        )

    voice_name = pick_google_chirp3_voice(voice_hint, seg_type)
    lang_code = "es-ES" if voice_name.startswith("es-ES-") else "es-US"
    base_rate = 1.05 if seg_type == "ad" else _EMOTION_SPEAKING_RATE.get(emotion, 1.00)
    speaking_rate = max(1.0, min(2.0, base_rate))

    payload = {
        "input": {"text": safe_text},
        "voice": {
            "languageCode": lang_code,
            "name": voice_name,
        },
        "audioConfig": {
            "audioEncoding": "MP3",
            "speakingRate": speaking_rate,
        },
    }

    backoffs = [3.0, 8.0, 15.0, 25.0]
    last_error: Exception | None = None

    for attempt_idx, wait_sec in enumerate(backoffs, start=1):
        # Respetar límite oficial de 200 RPM (espaciado mínimo 0.35s)
        elapsed_since_last = time.time() - _LAST_REQ_TS
        if elapsed_since_last < MIN_REQUEST_INTERVAL_SEC:
            time.sleep(MIN_REQUEST_INTERVAL_SEC - elapsed_since_last)

        t0 = time.time()
        _LAST_REQ_TS = t0
        try:
            resp = requests.post(
                GOOGLE_TTS_URL,
                params={"key": api_key},
                json=payload,
                timeout=30,
            )
            gen_sec = time.time() - t0
            if resp.status_code == 200:
                body = resp.json()
                audio_b64 = body.get("audioContent") or ""
                audio_bytes = base64.b64decode(audio_b64)
                if len(audio_bytes) > 200:
                    out_mp3.write_bytes(audio_bytes)
                    _record_google_usage(char_cost)
                    return voice_name, gen_sec
                raise RuntimeError("Google Cloud TTS devolvió audio vacío.")

            if resp.status_code in (400, 401, 403):
                detail = resp.text[:350]
                if resp.status_code in (401, 403) or "API_KEY" in detail or "SERVICE_DISABLED" in detail:
                    raise GoogleTTSQuotaLimitError(
                        f"Error de credenciales o API deshabilitada en Google Cloud TTS (HTTP {resp.status_code}): {detail}"
                    )
                raise RuntimeError(f"Google Cloud TTS HTTP {resp.status_code}: {detail}")

            if resp.status_code == 429 or resp.status_code >= 500:
                last_error = RuntimeError(f"Google Cloud TTS HTTP {resp.status_code}: {resp.text[:200]}")
                print(
                    f"      [Reintento Google TTS] HTTP {resp.status_code} ({attempt_idx}/{len(backoffs)}). "
                    f"Esperando {wait_sec:.1f}s..."
                )
                time.sleep(wait_sec)
                continue

            raise RuntimeError(f"Google Cloud TTS error HTTP {resp.status_code}: {resp.text[:250]}")
        except GoogleTTSQuotaLimitError:
            raise
        except requests.RequestException as exc:
            last_error = exc
            print(
                f"      [Reintento Google TTS] Red ({attempt_idx}/{len(backoffs)}): "
                f"{type(exc).__name__}. Esperando {wait_sec:.1f}s..."
            )
            time.sleep(wait_sec)

    raise RuntimeError(f"Google Cloud TTS falló tras {len(backoffs)} intentos: {last_error}")
