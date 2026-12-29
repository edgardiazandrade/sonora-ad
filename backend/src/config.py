"""Configuración de perfiles de voz 100% español neutro mexicano (es-MX) para Azure y Edge-TTS."""

from __future__ import annotations

VOICE_MX_FEMALE = "es-MX-DaliaNeural"
VOICE_MX_MALE = "es-MX-JorgeNeural"
# Voz exclusiva y grave en Azure AI Speech (capa gratuita F0) para Audiodescripción
VOICE_MX_AD_AZURE = "es-MX-YagoNeural"
# Respaldo en Edge-TTS cuando Azure no está configurado
VOICE_MX_AD_EDGE = "es-MX-JorgeNeural"

# Prosodia distinta cuando se usa Edge-TTS como respaldo para AD
AD_TTS_PITCH = "-6Hz"
AD_TTS_RATE = "+4%"

VOICE_PROFILES: dict[str, str] = {
    "narrator_ad": VOICE_MX_AD_AZURE,
    "female_young": VOICE_MX_FEMALE,
    "female_adult": VOICE_MX_FEMALE,
    "female_child": VOICE_MX_FEMALE,
    "male_young": VOICE_MX_MALE,
    "male_adult": VOICE_MX_MALE,
    "male_child": VOICE_MX_MALE,
    "narrator_story": VOICE_MX_FEMALE,
}

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash-lite"
GEMINI_MODEL_FALLBACKS: tuple[str, ...] = (
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
)
RETIRED_OR_INVALID_GEMINI_MODELS: frozenset[str] = frozenset(
    {
        "gemini-1.5-flash",
        "gemini-1.5-pro",
        "gemini-2.0-flash",
        "gemini-2.0-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
        "gemini-4-hydrogen",
        "gemini-helium",
    }
)


def resolve_gemini_model(preferred: str | None = None) -> str:
    """Devuelve un modelo Gemini vigente, sustituyendo modelos retirados o internos."""
    cand = (preferred or "").strip()
    if not cand or cand in RETIRED_OR_INVALID_GEMINI_MODELS:
        return DEFAULT_GEMINI_MODEL
    return cand


def get_gemini_model_candidates(preferred: str | None = None) -> list[str]:
    """Lista ordenada y deduplicada de modelos Gemini vigentes con respaldo centralizado."""
    primary = resolve_gemini_model(preferred)
    return list(dict.fromkeys([primary, *GEMINI_MODEL_FALLBACKS]))


def get_voice_for_profile(profile: str, speaker_index: int = 0, use_azure: bool = False) -> str:
    """Devuelve siempre una voz es-MX estable sin mezclar acentos de otros países."""
    if profile == "narrator_ad":
        return VOICE_MX_AD_AZURE if use_azure else VOICE_MX_AD_EDGE
    if profile.startswith("male_"):
        return VOICE_MX_MALE
    return VOICE_MX_FEMALE
