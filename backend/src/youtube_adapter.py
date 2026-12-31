"""
Adaptador directo de YouTube para Gemini Developer API (sin yt-dlp, bgutil, QuickJS ni FFmpeg).

Envía URLs públicas de YouTube directamente mediante Part(file_data=FileData(file_uri=...))
y VideoMetadata(fps=0.5, start_offset=..., end_offset=...) en bloques de 360 segundos,
devolviendo EpisodeScript y Segment compatibles con overlay_exporter.py y manifest.json.
"""

from __future__ import annotations

import json
import os
import random
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import requests
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from src.analyzer import EpisodeScript, Segment
from src.config import DEFAULT_GEMINI_MODEL, get_gemini_model_candidates
from src.gemini_quota import check_gemini_quota_before_call, record_gemini_usage
from src.overlay_exporter import extract_youtube_video_id

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_CHUNK_SECONDS = 360
DEFAULT_DIRECT_FPS = 0.5
DEFAULT_MAX_RETRIES = 3

# Formato estricto MM:SS o MM:SS.s o HH:MM:SS(.s)
_MMSS_RE = re.compile(r"^\s*(?:(\d{1,2}):)?(\d{1,2}):(\d{2}(?:\.\d{1,3})?)\s*$")
_ISO8601_DUR_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$")
_LENGTH_SECONDS_RE = re.compile(r'"lengthSeconds"\s*:\s*"?(\d+)"?')
_META_DURATION_RE = re.compile(r'itemprop="duration"\s+content="(PT[^"]+)"')
_APPROX_DURATION_MS_RE = re.compile(r'"approxDurationMs"\s*:\s*"?(\d+)"?')
_PLAYABILITY_STATUS_RE = re.compile(r'"playabilityStatus"\s*:\s*\{[^}]{0,400}?"status"\s*:\s*"([A-Z_]+)"')
_PLAYABILITY_REASON_RE = re.compile(r'"playabilityStatus"\s*:\s*\{[^}]{0,500}?"reason"\s*:\s*"([^"]+)"')
_WATCH_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_VALID_VOICE_PROFILES: frozenset[str] = frozenset(
    {
        "narrator_ad",
        "female_young",
        "female_adult",
        "female_child",
        "male_young",
        "male_adult",
        "male_child",
        "narrator_story",
    }
)


class YouTubeAdapterError(RuntimeError):
    """Error controlado del adaptador directo de YouTube."""

    def __init__(self, category: str, message: str) -> None:
        self.category = category
        super().__init__(f"[youtube_adapter:{category}] {message}")


@dataclass(frozen=True)
class YouTubeVideoInfo:
    video_id: str
    canonical_url: str
    title: str
    duration_sec: float
    duration_source: str


VoiceProfileLiteral = Literal[
    "narrator_ad",
    "female_young",
    "female_adult",
    "female_child",
    "male_young",
    "male_adult",
    "male_child",
    "narrator_story",
]

# Detección heurística de frases de diálogo que quedaron sin traducir al español (inglés)
_EN_FUNCTION_WORDS: frozenset[str] = frozenset(
    {
        "the", "and", "that", "this", "with", "have", "from", "they", "what", "when",
        "where", "there", "their", "about", "would", "could", "should", "your", "you",
        "are", "was", "were", "been", "being", "will", "just", "know", "think", "look",
        "want", "need", "make", "take", "come", "going", "don't", "can't", "won't",
        "didn't", "doesn't", "isn't", "aren't", "i'm", "you're", "we're", "they're",
        "it's", "that's", "there's", "let's", "because", "really", "follow", "love",
        "our", "we", "he", "she", "him", "her", "his", "not", "but", "for", "why",
    }
)
_ES_SIGNAL_WORDS: frozenset[str] = frozenset(
    {
        "el", "la", "los", "las", "un", "una", "unos", "unas", "de", "del", "que",
        "en", "por", "para", "con", "sin", "sobre", "pero", "porque", "como", "cuando",
        "donde", "quien", "estoy", "está", "están", "estamos", "eres", "somos", "son",
        "tengo", "tienes", "tiene", "tenemos", "hacer", "hace", "vamos", "aquí", "allí",
        "muy", "más", "también", "sí", "qué", "cómo", "cuándo", "dónde", "quién",
    }
)
_WORD_TOKEN_RE = re.compile(r"[A-Za-záéíóúüñÁÉÍÓÚÜÑ']+")


def detect_untranslated_english(text: str) -> bool:
    """
    Detecta frases de diálogo que permanecieron en inglés sin traducir al español,
    sin penalizar nombres propios, marcas o términos técnicos breves.
    """
    clean = (text or "").strip()
    if not clean:
        return False
    tokens = [t.lower() for t in _WORD_TOKEN_RE.findall(clean)]
    if len(tokens) < 4:
        return False
    en_hits = sum(1 for t in tokens if t in _EN_FUNCTION_WORDS)
    es_hits = sum(1 for t in tokens if t in _ES_SIGNAL_WORDS)
    has_es_diacritic = any(ch in clean for ch in "áéíóúüñÁÉÍÓÚÜÑ¿¡")
    # Frase entera en inglés o cláusula en inglés incrustada sin traducir
    if en_hits >= 3 and es_hits == 0 and not has_es_diacritic:
        return True
    if en_hits >= 4 and (en_hits / len(tokens)) >= 0.35 and en_hits > es_hits * 2:
        return True
    return False


class TranslationRepairItem(BaseModel):
    index: int
    translated_text: str


class TranslationRepairResponse(BaseModel):
    items: list[TranslationRepairItem] = Field(default_factory=list)


class DirectBlockSegment(BaseModel):
    start_time: str = Field(..., description="Marca de inicio en formato texto estricto MM:SS.s (ej. '01:24.5').")
    end_time: str = Field(..., description="Marca de fin en formato texto estricto MM:SS.s (ej. '01:29.0').")
    type: Literal["dialogue", "ad"] = Field(..., description="'ad' para audiodescripción o 'dialogue' para doblaje.")
    speaker_id: str = Field(default="AD", description="Identificador breve del hablante o 'AD'.")
    character_name: str = Field(default="Narrador", description="Nombre del personaje o 'Narrador'.")
    voice_profile: VoiceProfileLiteral = Field(
        default="narrator_ad",
        description=(
            "Perfil de voz exacto según la voz percibida: 'narrator_ad' (audiodescripción), "
            "'male_young' (hombre joven), 'male_adult' (hombre adulto o anciano), 'male_child' (niño), "
            "'female_young' (mujer joven), 'female_adult' (mujer adulta o anciana), 'female_child' (niña), "
            "o 'narrator_story' (respaldo neutral cuando la voz sea ambigua)."
        ),
    )
    emotion: str = Field(default="neutral", description="neutral, excited, angry, cheerful, sad o whispering.")
    is_thought: bool = Field(default=False)
    is_silent_gap: bool = Field(default=False)
    text: str = Field(..., description="Texto conciso estrictamente en español mexicano (es-MX).")


class DirectBlockResponse(BaseModel):
    summary_es_mx: str = Field(default="", description="Resumen breve (1-2 frases) de este bloque en español.")
    audio_is_spanish: bool = Field(
        default=False,
        description="True si el idioma hablado principal del video en este bloque ya es español.",
    )
    characters_identified: list[str] = Field(default_factory=list)
    segments: list[DirectBlockSegment] = Field(default_factory=list)


def validate_youtube_url(url: str) -> tuple[str, str]:
    """Valida que la URL pertenezca a YouTube y devuelve (video_id, canonical_url)."""
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        raise YouTubeAdapterError("invalid_url", "La URL debe iniciar con https:// y pertenecer a YouTube.")
    vid = extract_youtube_video_id(raw)
    if not vid:
        raise YouTubeAdapterError("invalid_url", "La URL proporcionada no es un enlace válido de YouTube.")
    return vid, f"https://www.youtube.com/watch?v={vid}"


def parse_mmss_to_seconds(ts: str) -> float | None:
    """
    Convierte de forma determinista una marca textual MM:SS(.s) o HH:MM:SS(.s) a segundos.
    Rechaza números planos ambiguos y formatos malformados devolviendo None.
    """
    if not isinstance(ts, str):
        return None
    m = _MMSS_RE.match(ts)
    if not m:
        return None
    h_str, m_str, s_str = m.groups()
    hours = int(h_str) if h_str is not None else 0
    minutes = int(m_str)
    seconds = float(s_str)
    if minutes >= 60 and h_str is not None:
        return None
    if seconds >= 60.0:
        return None
    total = hours * 3600.0 + minutes * 60.0 + seconds
    return round(total, 2) if total >= 0.0 else None


def _parse_iso8601_duration(iso_dur: str) -> float | None:
    m = _ISO8601_DUR_RE.match((iso_dur or "").strip())
    if not m:
        return None
    h = int(m.group(1) or 0)
    mn = int(m.group(2) or 0)
    s = int(m.group(3) or 0)
    total = float(h * 3600 + mn * 60 + s)
    return total if total > 0 else None


def _extract_duration_from_watch_html(html: str) -> tuple[float | None, str]:
    """Extrae la duración real (>0 s) desde metadatos estructurados del HTML watch sin inventar valores."""
    m_len = _LENGTH_SECONDS_RE.search(html)
    if m_len:
        parsed_len = float(int(m_len.group(1)))
        if parsed_len > 0:
            return parsed_len, "youtube_watch_length_seconds"

    m_meta = _META_DURATION_RE.search(html)
    if m_meta:
        parsed_iso = _parse_iso8601_duration(m_meta.group(1))
        if parsed_iso and parsed_iso > 0:
            return parsed_iso, "youtube_watch_meta_iso8601"

    m_approx = _APPROX_DURATION_MS_RE.search(html)
    if m_approx:
        ms_val = int(m_approx.group(1))
        if ms_val >= 1000:
            return float(round(ms_val / 1000.0)), "youtube_watch_approx_duration_ms"

    return None, ""


def fetch_youtube_metadata_no_ytdlp(
    video_id: str,
    canonical_url: str,
    timeout_sec: float = 12.0,
) -> YouTubeVideoInfo:
    """
    Obtiene título y duración real del video de YouTube SIN yt-dlp ni descarga de video:
    1) YouTube Data API v3 (si YOUTUBE_API_KEY está configurada — inmune a bloqueos por IP de datacenter).
    2) oEmbed público (título y disponibilidad) + extracción estructurada de la página watch
       (lengthSeconds, <meta itemprop="duration">, approxDurationMs).
    Clasifica explícitamente disponibilidad, autenticación, cuota, HTTP, timeout y duración desconocida.
    """
    title = f"YouTube_{video_id}"
    duration_sec: float | None = None
    duration_source = ""
    last_meta_error: tuple[str, str] | None = None

    yt_api_key = (os.getenv("YOUTUBE_API_KEY") or "").strip()
    if yt_api_key:
        try:
            resp = requests.get(
                "https://www.googleapis.com/youtube/v3/videos",
                params={"part": "snippet,contentDetails", "id": video_id, "key": yt_api_key},
                timeout=timeout_sec,
            )
            if resp.status_code == 200:
                items = (resp.json() or {}).get("items") or []
                if not items:
                    print(f"[YouTubeMeta] Data API v3 devolvió items=[] para {video_id} (no disponible/privado).")
                    raise YouTubeAdapterError(
                        "video_restricted",
                        "El video es privado, fue eliminado o no está disponible públicamente en YouTube.",
                    )
                snippet = items[0].get("snippet") or {}
                details = items[0].get("contentDetails") or {}
                if snippet.get("title"):
                    title = str(snippet["title"]).strip()
                duration_sec = _parse_iso8601_duration(str(details.get("duration") or ""))
                if duration_sec:
                    duration_source = "youtube_data_api_v3"
                    print(f"[YouTubeMeta] Metadatos obtenidos vía youtube_data_api_v3 ({duration_sec:.0f}s).")
            else:
                body_low = (resp.text or "").lower()
                if resp.status_code in (400, 401) and ("keyinvalid" in body_low or "api key not valid" in body_low):
                    print(f"[YouTubeMeta] YouTube Data API v3 rechazó la clave (HTTP {resp.status_code}).")
                    raise YouTubeAdapterError(
                        "youtube_api_key_invalid",
                        "La clave YOUTUBE_API_KEY configurada en el servidor es inválida.",
                    )
                if resp.status_code == 403 and (
                    "quotaexceeded" in body_low
                    or "dailylimitexceeded" in body_low
                    or "ratelimitexceeded" in body_low
                ):
                    print("[YouTubeMeta] Cuota de YouTube Data API v3 agotada (HTTP 403); intentando respaldo HTML...")
                    last_meta_error = (
                        "youtube_api_quota",
                        "Se agotó la cuota diaria de YouTube Data API v3 y el respaldo HTML no devolvió duración.",
                    )
                else:
                    print(f"[YouTubeMeta] YouTube Data API v3 devolvió HTTP {resp.status_code}; intentando respaldo HTML...")
                    last_meta_error = (
                        "http_error",
                        f"YouTube Data API v3 respondió HTTP {resp.status_code}.",
                    )
        except YouTubeAdapterError:
            raise
        except requests.Timeout:
            print("[YouTubeMeta] Timeout consultando YouTube Data API v3; intentando respaldo HTML...")
            last_meta_error = ("timeout", "Tiempo de espera agotado al consultar YouTube Data API v3.")
        except requests.RequestException as exc:
            print(f"[YouTubeMeta] Error de red en YouTube Data API v3 ({type(exc).__name__}); intentando respaldo HTML...")
            last_meta_error = ("http_error", f"Error de red al consultar YouTube Data API v3 ({type(exc).__name__}).")

    oembed_unavailable_status: int | None = None
    if duration_sec is None:
        # Título y señal de disponibilidad por oEmbed oficial (sin API key)
        try:
            oembed = requests.get(
                "https://www.youtube.com/oembed",
                params={"url": canonical_url, "format": "json"},
                timeout=timeout_sec,
            )
            if oembed.status_code == 200:
                otitle = (oembed.json() or {}).get("title")
                if otitle:
                    title = str(otitle).strip()
            elif oembed.status_code in (400, 401, 403, 404):
                oembed_unavailable_status = oembed.status_code
                print(f"[YouTubeMeta] oEmbed devolvió HTTP {oembed.status_code} para {video_id}.")
            else:
                print(f"[YouTubeMeta] oEmbed devolvió HTTP {oembed.status_code} para {video_id}.")
        except requests.Timeout:
            print("[YouTubeMeta] Timeout consultando oEmbed de YouTube.")
        except requests.RequestException as exc:
            print(f"[YouTubeMeta] Error de red consultando oEmbed ({type(exc).__name__}).")

        # Duración desde metadatos estructurados en la página watch (sin descargar media)
        try:
            page = requests.get(
                canonical_url,
                headers={
                    "User-Agent": _WATCH_USER_AGENT,
                    "Accept-Language": "es-MX,es;q=0.9,en;q=0.8",
                    "Cookie": "SOCS=CAI",
                },
                timeout=timeout_sec,
            )
            final_url = str(getattr(page, "url", "") or "")
            if page.status_code == 200:
                html = page.text or ""
                consent_wall = "consent.youtube.com" in final_url or "consent.google.com" in final_url
                m_status = _PLAYABILITY_STATUS_RE.search(html)
                play_status = m_status.group(1) if m_status else ""
                m_reason = _PLAYABILITY_REASON_RE.search(html)
                play_reason = m_reason.group(1) if m_reason else ""

                if play_status in ("ERROR", "UNPLAYABLE"):
                    print(f"[YouTubeMeta] playabilityStatus={play_status} para {video_id}: {play_reason}")
                    raise YouTubeAdapterError(
                        "video_restricted",
                        f"El video no está disponible públicamente en YouTube ({play_reason or play_status}).",
                    )

                duration_sec, duration_source = _extract_duration_from_watch_html(html)
                if duration_sec is not None:
                    print(f"[YouTubeMeta] Duración obtenida vía {duration_source} ({duration_sec:.0f}s).")
                else:
                    if play_status == "LOGIN_REQUIRED" or "Sign in to confirm" in html or consent_wall:
                        diag = "consent_wall" if consent_wall else (play_status or "bot_verification")
                        print(f"[YouTubeMeta] Página watch bloqueada ({diag}) para {video_id}; falta YOUTUBE_API_KEY.")
                        raise YouTubeAdapterError(
                            "youtube_metadata_blocked",
                            "YouTube bloqueó la consulta HTML de metadatos desde la IP del servidor. "
                            "Configura YOUTUBE_API_KEY en el servidor para consultar la API oficial.",
                        )
                    if oembed_unavailable_status is not None:
                        raise YouTubeAdapterError(
                            "video_restricted",
                            f"El video no está disponible públicamente en YouTube (oEmbed HTTP {oembed_unavailable_status}).",
                        )
            else:
                print(f"[YouTubeMeta] Página watch devolvió HTTP {page.status_code} para {video_id}.")
                if last_meta_error is None:
                    last_meta_error = (
                        "http_error",
                        f"YouTube devolvió HTTP {page.status_code} al consultar los metadatos del video.",
                    )
        except YouTubeAdapterError:
            raise
        except requests.Timeout:
            print(f"[YouTubeMeta] Timeout al consultar página watch de YouTube para {video_id}.")
            if last_meta_error is None:
                last_meta_error = (
                    "timeout",
                    "Tiempo de espera agotado al obtener los metadatos del video de YouTube.",
                )
        except requests.RequestException as exc:
            print(f"[YouTubeMeta] Error de red al consultar página watch ({type(exc).__name__}).")
            if last_meta_error is None:
                last_meta_error = (
                    "http_error",
                    f"Error de red al obtener los metadatos del video de YouTube ({type(exc).__name__}).",
                )

    if duration_sec is None or duration_sec <= 0:
        if last_meta_error is not None:
            raise YouTubeAdapterError(last_meta_error[0], last_meta_error[1])
        raise YouTubeAdapterError(
            "duration_unknown",
            "No se pudo determinar la duración real del video de YouTube de forma segura.",
        )

    return YouTubeVideoInfo(
        video_id=video_id,
        canonical_url=canonical_url,
        title=title,
        duration_sec=duration_sec,
        duration_source=duration_source,
    )


def build_time_blocks(duration_sec: float, chunk_sec: int = DEFAULT_CHUNK_SECONDS) -> list[tuple[int, int]]:
    """Divide la duración total en bloques deterministas de chunk_sec (por defecto 360 s)."""
    if duration_sec <= 0:
        raise YouTubeAdapterError("invalid_duration", "La duración del video debe ser mayor a 0 segundos.")
    step = max(60, int(chunk_sec))
    total = int(round(duration_sec))
    blocks: list[tuple[int, int]] = []
    cur = 0
    while cur < total:
        end = min(total, cur + step)
        if end > cur:
            blocks.append((cur, end))
        cur = end
    return blocks


def _resolve_voice_profile(
    seg_type: Literal["dialogue", "ad"],
    raw_profile: str,
    character_name: str,
    character_voice_map: dict[str, str] | None = None,
) -> str:
    """
    Asigna y mantiene consistente el perfil de voz entre bloques.
    Usa 'narrator_story' como respaldo neutral para diálogos ambiguos (nunca 'female_young' universal).
    """
    if seg_type == "ad":
        return "narrator_ad"

    char_key = re.sub(r"\s+", " ", (character_name or "").strip().lower())
    chosen = raw_profile if (raw_profile in _VALID_VOICE_PROFILES and raw_profile != "narrator_ad") else "narrator_story"

    if character_voice_map is not None and char_key and char_key not in {"narrador", "voz", "desconocido", "speaker"}:
        existing = character_voice_map.get(char_key)
        if existing:
            return existing
        # Si ya viene un perfil específico (distinto del respaldo neutral), fijarlo para el personaje
        if chosen != "narrator_story":
            character_voice_map[char_key] = chosen
        else:
            character_voice_map[char_key] = "narrator_story"
    return chosen


def normalize_and_validate_block_segments(
    raw_segments: list[DirectBlockSegment],
    *,
    block_start_sec: float,
    block_end_sec: float,
    mode: Literal["dub", "ad", "both"],
    video_duration_sec: float | None = None,
    character_voice_map: dict[str, str] | None = None,
    drop_reasons_out: dict[str, int] | None = None,
) -> tuple[list[Segment], int]:
    """
    Convierte marcas MM:SS.s a segundos, valida límites de bloque y duración real del video,
    registra el motivo específico de cada descarte, mantiene consistencia de voz y resuelve solapamientos.
    """
    block_dur = max(1.0, block_end_sec - block_start_sec)
    max_allowed_sec = min(block_end_sec, video_duration_sec) if video_duration_sec is not None else block_end_sec
    valid: list[Segment] = []
    reasons: dict[str, int] = drop_reasons_out if drop_reasons_out is not None else {}

    def _drop(reason: str) -> None:
        reasons[reason] = reasons.get(reason, 0) + 1

    for item in raw_segments:
        text = (item.text or "").strip()
        if not text or text == "...":
            _drop("empty_text")
            continue
        if mode == "ad" and item.type != "ad":
            continue
        if mode == "dub" and item.type != "dialogue":
            continue

        start_s = parse_mmss_to_seconds(item.start_time)
        end_s = parse_mmss_to_seconds(item.end_time)
        if start_s is None or end_s is None:
            _drop("malformed_timestamp")
            continue

        # Si el modelo devolvió tiempos relativos al inicio del bloque (0..block_dur) en un bloque >0,
        # desplazar a tiempo absoluto solo si cae claramente dentro del rango relativo.
        if block_start_sec > 0 and start_s < block_start_sec and end_s <= (block_dur + 2.0):
            start_s = round(start_s + block_start_sec, 2)
            end_s = round(end_s + block_start_sec, 2)

        # Validaciones estrictas
        if start_s < 0.0 or end_s <= start_s:
            _drop("negative_or_inverted_range")
            continue
        if (end_s - start_s) > block_dur:
            _drop("exceeds_block_duration")
            continue
        if start_s < (block_start_sec - 2.0) or start_s > max_allowed_sec:
            _drop("out_of_block_range")
            continue

        start_clamped = round(max(block_start_sec, min(max_allowed_sec - 0.2, start_s)), 2)
        end_clamped = round(min(max_allowed_sec, max(start_clamped + 0.2, end_s)), 2)
        if end_clamped <= start_clamped:
            _drop("exceeds_video_duration")
            continue

        char_name = (item.character_name or ("Narrador" if item.type == "ad" else "Voz")).strip()[:40]
        vprof = _resolve_voice_profile(
            item.type,
            item.voice_profile,
            char_name,
            character_voice_map=character_voice_map,
        )
        valid.append(
            Segment(
                type=item.type,
                start_sec=start_clamped,
                end_sec=end_clamped,
                speaker_id=(item.speaker_id or ("AD" if item.type == "ad" else "SPEAKER")).strip()[:24],
                character_name=char_name,
                voice_profile=vprof,
                emotion=(item.emotion or "neutral").strip().lower(),
                is_thought=bool(item.is_thought),
                text=text,
            )
        )

    # Orden cronológico y corrección de solapamientos directos dentro del bloque
    valid.sort(key=lambda s: (s.start_sec, s.end_sec))
    non_overlapping: list[Segment] = []
    for seg in valid:
        if non_overlapping and seg.start_sec < non_overlapping[-1].end_sec:
            prev = non_overlapping[-1]
            if seg.end_sec <= prev.end_sec:
                _drop("covered_duplicate")
                continue
            adjusted_start = round(prev.end_sec + 0.1, 2)
            if adjusted_start >= seg.end_sec:
                _drop("unresolvable_overlap")
                continue
            seg = seg.model_copy(update={"start_sec": adjusted_start})
        non_overlapping.append(seg)

    dropped = sum(reasons.values()) if drop_reasons_out is None else sum(
        reasons.get(k, 0) for k in reasons
    )
    return non_overlapping, dropped


def _classify_gemini_api_error(exc: Exception) -> str:
    msg = str(exc)
    low = msg.lower()
    if "api_key_invalid" in low or "api key not valid" in low:
        return "api_key_invalid"
    if "403" in low or "permission_denied" in low:
        return "permission_denied"
    if "404" in low or "not_found" in low or "is no longer available" in low:
        return "model_not_found"
    if "429" in low or "resource_exhausted" in low or "quota" in low:
        return "rate_limit_429"
    if "503" in low or "unavailable" in low or "high demand" in low:
        return "service_unavailable_503"
    if "timeout" in low or "timed out" in low:
        return "timeout"
    if "400" in low or "invalid_argument" in low:
        if "empty, corrupted, or malformed" in low or "empty" in low:
            return "empty_media_400"
        return "invalid_argument_400"
    return "unknown"


def _build_block_prompt(
    *,
    mode: Literal["dub", "ad", "both"],
    block_start_sec: int,
    block_end_sec: int,
    prior_summary: str,
    prior_characters: list[str],
    general_video: bool,
    character_voice_map: dict[str, str] | None = None,
    extended_ad: bool = False,
) -> str:
    m_start, s_start = divmod(block_start_sec, 60)
    m_end, s_end = divmod(block_end_sec, 60)
    range_label = f"{m_start:02d}:{s_start:02d} a {m_end:02d}:{s_end:02d}"

    mode_instructions = {
        "ad": (
            "Genera ÚNICAMENTE segmentos de audiodescripción (type='ad', voice_profile='narrator_ad') "
            "ubicados en pausas o intervalos sin diálogo (is_silent_gap=true)."
        ),
        "dub": (
            "Genera ÚNICAMENTE segmentos de doblaje estrictamente en español mexicano natural (es-MX, type='dialogue'). "
            "TRADUCE TODO el diálogo hablado al español mexicano (NO dejes oraciones en inglés); "
            "conserva sin traducir únicamente nombres propios, marcas y términos técnicos. "
            "Clasifica voice_profile según la voz real escuchada: male_young, male_adult (hombres adultos/ancianos), "
            "male_child, female_young, female_adult (mujeres adultas/ancianas), female_child, o narrator_story si es ambigua."
        ),
        "both": (
            "Genera segmentos de audiodescripción (type='ad', voice_profile='narrator_ad') en pausas visuales Y "
            "segmentos de doblaje estrictamente en español mexicano natural (es-MX, type='dialogue'). "
            "TRADUCE TODO el diálogo hablado al español mexicano (NO dejes oraciones en inglés), conservando nombres propios y marcas. "
            "Asigna voice_profile exacto para cada hablante (male_young, male_adult, male_child, female_young, female_adult, female_child, o narrator_story si es ambigua). "
            "Si el audio hablado del video YA está en español, marca audio_is_spanish=true y genera únicamente segmentos type='ad'."
        ),
    }[mode]

    context_block = ""
    if prior_summary or prior_characters:
        char_entries: list[str] = []
        vmap = character_voice_map or {}
        for ch in prior_characters[:12]:
            ck = re.sub(r"\s+", " ", ch.strip().lower())
            vp = vmap.get(ck)
            char_entries.append(f"{ch} ({vp})" if vp else ch)
        context_block = (
            f"\nContexto narrativo previo (mantén continuidad, nombres exactos y mismo voice_profile por personaje):\n"
            f"- Resumen anterior: {prior_summary}\n"
            f"- Personajes identificados: {', '.join(char_entries)}\n"
        )

    ad_modality_block = ""
    if mode in ("ad", "both"):
        if extended_ad:
            ad_modality_block = (
                "\nMODALIDAD DE AUDIODESCRIPCIÓN SOLICITADA: EXTENDIDA (extended_ad=true).\n"
                "- Prioriza conservar TODAS las descripciones visuales importantes.\n"
                "- NO elimines ni descartes descripciones relevantes solo porque coincidan con diálogos o falte una pausa silenciosa.\n"
                "- Conserva las descripciones que requieran pausa automática del video en el reproductor.\n"
            )
        else:
            ad_modality_block = (
                "\nMODALIDAD DE AUDIODESCRIPCIÓN SOLICITADA: NORMAL (extended_ad=false).\n"
                "- Prioriza descripciones concisas integradas en pausas o espacios disponibles (is_silent_gap=true).\n"
                "- Evita superposiciones con diálogos importantes manteniendo una narración sincronizada y natural.\n"
            )

    style = "video general / documental / entretenimiento" if general_video else "anime / ficción"
    return (
        f"Analiza este fragmento de YouTube ({range_label}, estilo {style}) para accesibilidad visual en español mexicano (es-MX).\n"
        f"{mode_instructions}\n"
        f"{ad_modality_block}"
        "REGLAS ESTRICTAS:\n"
        f"- Escribe start_time y end_time EXCLUSIVAMENTE en formato texto MM:SS.s (ejemplo: '{m_start:02d}:12.5').\n"
        "- NUNCA escribas números decimales sin dos puntos.\n"
        f"- Todas las marcas deben corresponder al rango absoluto {range_label} sin exceder el final del fragmento.\n"
        "- Mantén orden cronológico estricto sin solapar segmentos.\n"
        "- Todo el texto (text y summary_es_mx) debe estar en español mexicano (es-MX), conservando nombres propios y marcas.\n"
        "- Identifica personajes, objetos, acciones relevantes y cambios de escena.\n"
        "- Incluye summary_es_mx (1-2 frases breves del bloque) y characters_identified."
        f"{context_block}"
    )


def _repair_untranslated_dialogues(
    *,
    client: genai.Client,
    model_name: str,
    segments: list[Segment],
) -> tuple[list[Segment], int]:
    """
    Ejecuta a lo sumo 1 llamada ligera de solo texto para traducir diálogos que hayan
    quedado en inglés sin traducir, preservando nombres propios y marcas.
    """
    flagged: list[tuple[int, str]] = [
        (idx, seg.text)
        for idx, seg in enumerate(segments)
        if seg.type == "dialogue" and detect_untranslated_english(seg.text)
    ]
    if not flagged:
        return segments, 0

    print(f"[YouTubeAdapter] Detectados {len(flagged)} diálogos con texto en inglés; ejecutando traducción de corrección...")
    lines = "\n".join(f"{idx}: {txt}" for idx, txt in flagged)
    prompt = (
        "Traduce ÚNICAMENTE las siguientes líneas de diálogo al español mexicano natural (es-MX). "
        "Conserva intactos los nombres propios, marcas y términos técnicos. "
        "Devuelve exactamente el mismo índice para cada línea.\n\n"
        f"{lines}"
    )
    updated = list(segments)
    try:
        check_gemini_quota_before_call()
        resp = client.models.generate_content(
            model=model_name,
            contents=[prompt],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=TranslationRepairResponse,
                temperature=0.1,
            ),
        )
        um = resp.usage_metadata
        p_tok = int(getattr(um, "prompt_token_count", 0) or 0)
        o_tok = int(getattr(um, "candidates_token_count", 0) or 0)
        t_tok = int(getattr(um, "total_token_count", 0) or (p_tok + o_tok))
        record_gemini_usage(p_tok, o_tok, t_tok, model=model_name)

        parsed = TranslationRepairResponse.model_validate_json(resp.text)
        for item in parsed.items:
            if 0 <= item.index < len(updated) and item.translated_text.strip():
                updated[item.index] = updated[item.index].model_copy(
                    update={"text": item.translated_text.strip()}
                )
    except Exception as exc:
        print(f"[YouTubeAdapter] Aviso: no se pudo reparar traducción automática ({type(exc).__name__}).")

    remaining = [
        (idx, seg.text)
        for idx, seg in enumerate(updated)
        if seg.type == "dialogue" and detect_untranslated_english(seg.text)
    ]
    for idx, txt in remaining:
        print(f"[YouTubeAdapter] Advertencia traducción pendiente seg#{idx}: {txt[:90]}")
    return updated, len(remaining)


def _call_gemini_for_block(
    *,
    client: genai.Client,
    canonical_url: str,
    model_candidates: list[str],
    block_start_sec: int,
    block_end_sec: int,
    fps: float,
    prompt: str,
    max_retries: int,
) -> tuple[DirectBlockResponse, str]:
    """Ejecuta una llamada controlada a Gemini para un bloque con reintentos, jitter y fallback solo ante 404."""
    video_part = types.Part(
        file_data=types.FileData(file_uri=canonical_url),
        video_metadata=types.VideoMetadata(
            fps=fps,
            start_offset=f"{block_start_sec}s",
            end_offset=f"{block_end_sec}s",
        ),
    )

    last_exc: Exception | None = None
    last_cat = "unknown"

    for model_idx, model_name in enumerate(model_candidates):
        for attempt in range(max_retries):
            check_gemini_quota_before_call()
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=[video_part, prompt],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=DirectBlockResponse,
                        temperature=0.2,
                    ),
                )
                um = resp.usage_metadata
                p_tok = int(getattr(um, "prompt_token_count", 0) or 0)
                o_tok = int(getattr(um, "candidates_token_count", 0) or 0)
                t_tok = int(getattr(um, "total_token_count", 0) or (p_tok + o_tok))
                record_gemini_usage(p_tok, o_tok, t_tok, model=model_name)

                parsed = DirectBlockResponse.model_validate_json(resp.text)
                print(
                    f"[YouTubeAdapter] Bloque {block_start_sec}s-{block_end_sec}s OK "
                    f"con modelo={model_name} (tokens={t_tok}, segs={len(parsed.segments)})."
                )
                return parsed, model_name
            except Exception as exc:
                last_exc = exc
                last_cat = _classify_gemini_api_error(exc)

                # Errores fatales: detener inmediatamente SIN fallback ni reintento
                if last_cat == "api_key_invalid":
                    raise YouTubeAdapterError(
                        "api_key_invalid",
                        "La clave de Gemini API es inválida. Verifica tu configuración.",
                    ) from exc
                if last_cat == "permission_denied":
                    raise YouTubeAdapterError(
                        "video_restricted",
                        "El video no está disponible para acceso público desde Gemini (privado, eliminado o restringido).",
                    ) from exc
                if last_cat in ("empty_media_400", "invalid_argument_400"):
                    raise YouTubeAdapterError(
                        last_cat,
                        f"Gemini rechazó los parámetros o el bloque multimedia ({last_cat}): {str(exc)[:180]}",
                    ) from exc

                # Modelo no disponible (404): pasar al siguiente fallback sin desperdiciar reintentos
                if last_cat == "model_not_found":
                    print(f"[YouTubeAdapter] Modelo {model_name} no disponible (404); probando siguiente fallback...")
                    break

                # Errores recuperables: 429, 503, timeout -> backoff exponencial con jitter
                if last_cat in ("rate_limit_429", "service_unavailable_503", "timeout"):
                    if attempt < max_retries - 1:
                        delay = (2.0 ** (attempt + 1)) + random.uniform(0.2, 1.0)
                        print(
                            f"[YouTubeAdapter] {last_cat} en {model_name} "
                            f"(intento {attempt + 1}/{max_retries}); reintentando en {delay:.1f}s..."
                        )
                        time.sleep(delay)
                        continue
                    # Si agotó reintentos en 503/429 y hay otro modelo fallback, probarlo
                    if model_idx < len(model_candidates) - 1:
                        print(f"[YouTubeAdapter] {model_name} agotó reintentos ({last_cat}); probando fallback...")
                        break

                raise YouTubeAdapterError(
                    last_cat,
                    f"Error al analizar bloque {block_start_sec}s-{block_end_sec}s con Gemini: {str(exc)[:200]}",
                ) from exc

    raise YouTubeAdapterError(
        last_cat,
        f"No se pudo completar el bloque {block_start_sec}s-{block_end_sec}s tras reintentos ({last_exc}).",
    )


def analyze_youtube_direct_url(
    url: str,
    *,
    mode: Literal["dub", "ad", "both"] = "both",
    model: str | None = None,
    chunk_sec: int = DEFAULT_CHUNK_SECONDS,
    fps: float = DEFAULT_DIRECT_FPS,
    general_video: bool = True,
    extended_ad: bool = False,
    max_retries: int = DEFAULT_MAX_RETRIES,
    work_dir: Path | None = None,
    duration_override_sec: float | None = None,
    title_override: str | None = None,
    client_override: genai.Client | None = None,
) -> tuple[EpisodeScript, YouTubeVideoInfo, str]:
    """
    Analiza una URL pública de YouTube directamente en Gemini por bloques de 360 s (fps=0.5).
    Devuelve (EpisodeScript, YouTubeVideoInfo, model_used).
    """
    load_dotenv(PROJECT_ROOT / ".env")
    video_id, canonical_url = validate_youtube_url(url)

    if duration_override_sec is not None and duration_override_sec > 0:
        info = YouTubeVideoInfo(
            video_id=video_id,
            canonical_url=canonical_url,
            title=(title_override or f"YouTube_{video_id}").strip(),
            duration_sec=float(duration_override_sec),
            duration_source="override",
        )
    else:
        info = fetch_youtube_metadata_no_ytdlp(video_id, canonical_url)

    if client_override is not None:
        client = client_override
    else:
        api_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
        if not api_key or api_key.startswith("pega_aqui"):
            raise YouTubeAdapterError("api_key_missing", "Falta GEMINI_API_KEY para analizar el video.")
        client = genai.Client(api_key=api_key)

    preferred_model = model or os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL
    model_candidates = get_gemini_model_candidates(preferred_model)
    blocks = build_time_blocks(info.duration_sec, chunk_sec=chunk_sec)

    all_segments: list[Segment] = []
    summaries: list[str] = []
    known_characters: list[str] = []
    character_voice_map: dict[str, str] = {}
    last_model_used = model_candidates[0]
    total_drop_reasons: dict[str, int] = {}
    empty_invalid_blocks: list[int] = []
    empty_nontrivial_blocks: list[int] = []
    nontrivial_block_count = 0
    spanish_votes = 0

    ckpt_dir = (work_dir / f"yt_direct_{video_id}_{mode}") if work_dir is not None else None
    if ckpt_dir is not None:
        ckpt_dir.mkdir(parents=True, exist_ok=True)

    for idx, (b_start, b_end) in enumerate(blocks, start=1):
        print(f"[3/5] Analizando bloque {idx}/{len(blocks)} ({b_start}s-{b_end}s, {fps:g} fps) con Gemini URL directa...")
        ckpt_file = (ckpt_dir / f"block_{idx:03d}.json") if ckpt_dir is not None else None

        block_resp: DirectBlockResponse | None = None
        if ckpt_file is not None and ckpt_file.exists():
            try:
                block_resp = DirectBlockResponse.model_validate_json(ckpt_file.read_text(encoding="utf-8"))
                print(f"[YouTubeAdapter] Bloque {idx}/{len(blocks)} restaurado desde checkpoint local.")
            except Exception:
                block_resp = None

        if block_resp is None:
            prompt = _build_block_prompt(
                mode=mode,
                block_start_sec=b_start,
                block_end_sec=b_end,
                prior_summary=" ".join(summaries[-2:]),
                prior_characters=known_characters,
                general_video=general_video,
                character_voice_map=character_voice_map,
                extended_ad=extended_ad,
            )
            block_resp, last_model_used = _call_gemini_for_block(
                client=client,
                canonical_url=canonical_url,
                model_candidates=model_candidates,
                block_start_sec=b_start,
                block_end_sec=b_end,
                fps=fps,
                prompt=prompt,
                max_retries=max(1, max_retries),
            )
            if ckpt_file is not None:
                ckpt_file.write_text(block_resp.model_dump_json(indent=2), encoding="utf-8")

        if block_resp.audio_is_spanish:
            spanish_votes += 1
        if block_resp.summary_es_mx.strip():
            summaries.append(block_resp.summary_es_mx.strip())
            print(f"[SUMMARY_CHUNK] {block_resp.summary_es_mx.strip()}")
        for ch in block_resp.characters_identified:
            clean_ch = ch.strip()
            if clean_ch and clean_ch not in known_characters:
                known_characters.append(clean_ch)

        effective_mode: Literal["dub", "ad", "both"] = (
            "ad" if (mode == "both" and block_resp.audio_is_spanish) else mode
        )
        block_drop_reasons: dict[str, int] = {}
        block_segs, block_dropped = normalize_and_validate_block_segments(
            block_resp.segments,
            block_start_sec=float(b_start),
            block_end_sec=float(b_end),
            mode=effective_mode,
            video_duration_sec=info.duration_sec,
            character_voice_map=character_voice_map,
            drop_reasons_out=block_drop_reasons,
        )
        for reason, count in block_drop_reasons.items():
            total_drop_reasons[reason] = total_drop_reasons.get(reason, 0) + count
        if block_drop_reasons:
            print(f"[YouTubeAdapter] Bloque {idx}/{len(blocks)} descartes detallados: {block_drop_reasons}")

        # Distinguir bloque legítimamente silencioso/corto vs pérdida de contenido por datos inválidos
        block_len = b_end - b_start
        if block_len >= 120:
            nontrivial_block_count += 1
        if not block_segs:
            if block_resp.segments and block_dropped > 0:
                empty_invalid_blocks.append(idx)
                print(
                    f"[YouTubeAdapter] ADVERTENCIA: Bloque {idx}/{len(blocks)} perdió todos sus "
                    f"{len(block_resp.segments)} segmentos por validación ({block_drop_reasons})."
                )
            elif block_len >= 120 and effective_mode in ("ad", "both"):
                empty_nontrivial_blocks.append(idx)
                print(
                    f"[YouTubeAdapter] Aviso: Bloque {idx}/{len(blocks)} ({block_len}s) sin segmentos en modo {effective_mode}."
                )

        all_segments.extend(block_segs)

    # Orden final global sin solapamientos
    all_segments.sort(key=lambda s: (s.start_sec, s.end_sec))
    if not all_segments:
        raise YouTubeAdapterError(
            "empty_script",
            "Gemini no devolvió segmentos con marcas temporales válidas para este video.",
        )

    # Detectar pérdida significativa de contenido en videos multibloque
    if len(blocks) >= 2 and empty_invalid_blocks:
        raise YouTubeAdapterError(
            "incomplete_blocks",
            f"Bloques con pérdida total por timestamps/datos inválidos: {empty_invalid_blocks} de {len(blocks)}.",
        )
    if nontrivial_block_count >= 2 and len(empty_nontrivial_blocks) >= (nontrivial_block_count / 2):
        raise YouTubeAdapterError(
            "incomplete_blocks",
            f"Pérdida significativa de contenido: bloques vacíos {empty_nontrivial_blocks} de {len(blocks)}.",
        )

    # Reparación ligera de diálogos que hayan permanecido en inglés (solo si aplica)
    if mode in ("dub", "both"):
        all_segments, untranslated_remaining = _repair_untranslated_dialogues(
            client=client,
            model_name=last_model_used,
            segments=all_segments,
        )
        total_dialogues = sum(1 for s in all_segments if s.type == "dialogue")
        if total_dialogues >= 5 and untranslated_remaining > max(1, int(total_dialogues * 0.2)):
            raise YouTubeAdapterError(
                "untranslated_dialogue",
                f"{untranslated_remaining}/{total_dialogues} diálogos permanecieron en inglés sin traducir.",
            )

    total_dropped = sum(total_drop_reasons.values())
    if total_dropped:
        print(
            f"[YouTubeAdapter] Resumen de descartes ({total_dropped} total): {total_drop_reasons}"
        )

    final_summary = " ".join(summaries).strip()
    return EpisodeScript(summary=final_summary, segments=all_segments), info, last_model_used
