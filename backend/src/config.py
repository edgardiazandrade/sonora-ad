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

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"


def get_voice_for_profile(profile: str, speaker_index: int = 0, use_azure: bool = False) -> str:
    """Devuelve siempre una voz es-MX estable sin mezclar acentos de otros países."""
    if profile == "narrator_ad":
        return VOICE_MX_AD_AZURE if use_azure else VOICE_MX_AD_EDGE
    if profile.startswith("male_"):
        return VOICE_MX_MALE
    return VOICE_MX_FEMALE
