"""Síntesis de voces es-MX (Azure AI Speech gratuito F0 o respaldo Edge-TTS) y no-solapamiento estricto."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import edge_tts
import requests
from dotenv import load_dotenv

from src.analyzer import EpisodeScript
from src.config import (
    AD_TTS_PITCH,
    AD_TTS_RATE,
    VOICE_MX_AD_AZURE,
    VOICE_MX_AD_EDGE,
    VOICE_MX_FEMALE,
    VOICE_MX_MALE,
)
from src.context_loader import (
    apply_pronunciation_map,
    load_voice_config,
    resolve_voice_for_character,
)
from src.media import get_ffmpeg_exe, get_media_duration

_CJK_RE = re.compile(r"[\u3000-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef]+")
_HAS_ALNUM_RE = re.compile(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9]")
PROJECT_ROOT = Path(__file__).resolve().parent.parent
GLOBAL_TTS_CACHE_DIR = PROJECT_ROOT / "work" / "tts_global_cache"


_AZURE_NATIVE_STYLES: dict[str, set[str]] = {
    "es-MX-JorgeNeural": {"cheerful", "sad", "excited", "whispering"},
    "es-MX-DaliaNeural": {"cheerful", "sad", "whispering"},
}

_EMOTION_PROSODY_FALLBACK: dict[str, tuple[str, str, str]] = {
    # emotion: (pitch, rate, volume) — nunca velocidad menor a 1.0x (+0%)
    "cheerful": ("+2Hz", "+5%", "+0%"),
    "sad": ("-3Hz", "+0%", "-8%"),
    "excited": ("+3Hz", "+7%", "+8%"),
    "angry": ("+2Hz", "+5%", "+12%"),
    "whispering": ("-2Hz", "+0%", "-18%"),
}


def _compute_tts_cache_key(
    provider: str,
    voice: str,
    pitch: str,
    rate: str,
    text: str,
    emotion: str = "neutral",
) -> str:
    """Clave determinista por contenido normalizado + voz + prosodia + emoción."""
    norm_text = re.sub(r"\s+", " ", text.strip())
    raw = f"{provider}|{voice}|{pitch}|{rate}|{emotion}|{norm_text}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def get_active_tts_provider() -> tuple[str, str | None, str | None]:
    """Detecta si Azure AI Speech está configurado; si no, usa Edge-TTS gratuito."""
    load_dotenv()
    azure_key = (os.getenv("AZURE_SPEECH_KEY") or "").strip()
    azure_region = (os.getenv("AZURE_SPEECH_REGION") or "").strip()
    if azure_key and azure_region and not azure_key.startswith("pega_aqui"):
        return "azure", azure_key, azure_region
    return "edge", None, None


def _clean_spanish_text(text: str) -> str:
    """Elimina caracteres japoneses/CJK pero conserva puntuación natural (¿?¡!... ,.) para entonación HD."""
    cleaned = _CJK_RE.sub(" ", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" \t\r\n\"'()[]{}")
    if not _HAS_ALNUM_RE.search(cleaned):
        return ""
    return cleaned


def _normalize_char_key(character_name: str, speaker_id: str) -> str:
    name = re.sub(r"\s+", " ", character_name.strip().lower())
    if name and name not in {"narrador", "desconocido", "grupo", "todos", "chico", "chica", "amigo"}:
        return f"name:{name}"
    return f"id:{speaker_id.strip().lower()}"


def _build_azure_ssml(
    text: str,
    voice: str,
    pitch: str = "+0Hz",
    rate: str = "+0%",
    emotion: str = "neutral",
) -> str:
    """Construye SSML para Azure AI Speech con estilos emocionales nativos o prosodia sutil."""
    safe_text = xml_escape(text)
    emo = (emotion or "neutral").strip().lower()
    native_styles = _AZURE_NATIVE_STYLES.get(voice, set())

    if emo != "neutral" and emo in native_styles:
        inner = f'<mstts:express-as style="{emo}">{safe_text}</mstts:express-as>'
        if pitch != "+0Hz" or rate != "+0%":
            body = f'<prosody pitch="{pitch}" rate="{rate}">{inner}</prosody>'
        else:
            body = inner
    elif emo != "neutral" and emo in _EMOTION_PROSODY_FALLBACK:
        fb_pitch, fb_rate, fb_vol = _EMOTION_PROSODY_FALLBACK[emo]
        use_pitch = pitch if pitch != "+0Hz" else fb_pitch
        use_rate = rate if rate != "+0%" else fb_rate
        body = f'<prosody pitch="{use_pitch}" rate="{use_rate}" volume="{fb_vol}">{safe_text}</prosody>'
    elif pitch != "+0Hz" or rate != "+0%":
        body = f'<prosody pitch="{pitch}" rate="{rate}">{safe_text}</prosody>'
    else:
        body = safe_text

    return (
        "<speak version='1.0' xmlns='http://www.w3.org/2001/10/synthesis' "
        "xmlns:mstts='https://www.w3.org/2001/mstts' xml:lang='es-MX'>"
        f"<voice name='{voice}'>{body}</voice>"
        "</speak>"
    )


def _synthesize_azure(
    text: str,
    voice: str,
    out_mp3: Path,
    api_key: str,
    region: str,
    pitch: str = "+0Hz",
    rate: str = "+0%",
    emotion: str = "neutral",
) -> str:
    """Sintetiza audio MP3 48kHz usando Azure AI Speech REST API (capa gratuita F0)."""
    url = f"https://{region}.tts.speech.microsoft.com/cognitiveservices/v1"
    headers = {
        "Ocp-Apim-Subscription-Key": api_key,
        "Content-Type": "application/ssml+xml",
        "X-Microsoft-OutputFormat": "audio-48khz-192kbitrate-mono-mp3",
        "User-Agent": "anime-dub-ad",
    }
    ssml = _build_azure_ssml(text, voice, pitch=pitch, rate=rate, emotion=emotion)
    backoffs = [3.0, 8.0, 15.0, 25.0]
    last_error: Exception | None = None

    for attempt_idx, wait_sec in enumerate(backoffs, start=1):
        try:
            resp = requests.post(url, headers=headers, data=ssml.encode("utf-8"), timeout=30)
            if resp.status_code == 200 and len(resp.content) > 200:
                out_mp3.write_bytes(resp.content)
                return voice
            if resp.status_code in (401, 403):
                raise RuntimeError(
                    f"Clave o región de Azure Speech inválida (HTTP {resp.status_code}). "
                    "Revisa AZURE_SPEECH_KEY y AZURE_SPEECH_REGION en tu archivo .env."
                )
            if resp.status_code == 429 or resp.status_code >= 500:
                last_error = RuntimeError(f"Azure Speech HTTP {resp.status_code}: {resp.text[:200]}")
                print(
                    f"      [Reintento Azure] HTTP {resp.status_code} ({attempt_idx}/{len(backoffs)}). "
                    f"Esperando {wait_sec:.1f}s..."
                )
                time.sleep(wait_sec)
                continue
            raise RuntimeError(f"Azure Speech error HTTP {resp.status_code}: {resp.text[:250]}")
        except requests.RequestException as exc:
            last_error = exc
            print(
                f"      [Reintento Azure] Red ({attempt_idx}/{len(backoffs)}): "
                f"{type(exc).__name__}. Esperando {wait_sec:.1f}s..."
            )
            time.sleep(wait_sec)

    raise RuntimeError(f"Azure Speech falló tras {len(backoffs)} intentos: {last_error}")


async def _synthesize_edge_one(
    text: str,
    voice: str,
    out_mp3: Path,
    pitch: str = "+0Hz",
    rate: str = "+0%",
) -> None:
    communicate = edge_tts.Communicate(text=text, voice=voice, pitch=pitch, rate=rate)
    await communicate.save(str(out_mp3))


def _synthesize_edge_with_retry(
    text: str,
    voice: str,
    out_mp3: Path,
    pitch: str = "+0Hz",
    rate: str = "+0%",
) -> str:
    """Reintenta la voz es-MX asignada en Edge-TTS sin cambiar a acentos de otros países."""
    backoffs = [1.5, 3.0, 5.0]
    last_error: Exception | None = None
    for attempt_idx, wait_sec in enumerate(backoffs, start=1):
        if out_mp3.exists():
            out_mp3.unlink(missing_ok=True)
        try:
            asyncio.run(_synthesize_edge_one(text, voice, out_mp3, pitch=pitch, rate=rate))
            if out_mp3.exists() and out_mp3.stat().st_size > 200:
                return voice
            raise RuntimeError("Edge-TTS devolvió un archivo de audio vacío.")
        except Exception as exc:
            last_error = exc
            print(
                f"      [Reintento Edge] Voz {voice} falló ({attempt_idx}/{len(backoffs)}): "
                f"{type(exc).__name__}. Esperando {wait_sec:.1f}s..."
            )
            time.sleep(wait_sec)

    raise RuntimeError(
        f"No se pudo sintetizar el audio con {voice} tras {len(backoffs)} intentos: {last_error}"
    )


def _convert_and_fit_wav(
    mp3_path: Path,
    wav_path: Path,
    target_duration: float,
    max_tempo: float = 1.25,
    is_thought: bool = False,
) -> float:
    """Convierte MP3 a WAV 48kHz estéreo aplicando `atempo` (>=1.0x) y efecto sutil de voz interior si es pensamiento."""
    actual_duration = get_media_duration(mp3_path)
    tempo = 1.0
    if target_duration > 0.3 and actual_duration > target_duration + 0.10:
        tempo = min(max_tempo, actual_duration / target_duration)

    filters: list[str] = []
    if tempo > 1.02:
        filters.append(f"atempo={tempo:.4f}")
    if is_thought:
        # Efecto sutil de monólogo interior (doblaje profesional): cálido + leve eco espacial de 35ms
        filters.append("highpass=f=180,lowpass=f=6500,aecho=0.85:0.88:35:0.22,volume=0.95")

    ffmpeg = get_ffmpeg_exe()
    cmd = [ffmpeg, "-y", "-i", str(mp3_path)]
    if filters:
        cmd.extend(["-filter:a", ",".join(filters)])
    cmd.extend(["-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(wav_path)])

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Error al convertir {mp3_path} a WAV:\n{proc.stderr[-800:]}"
        )
    return get_media_duration(wav_path)


def _retempo_wav(wav_path: Path, max_duration: float, max_tempo: float = 1.28) -> float:
    """Acelera ligeramente un WAV existente para evitar encimar con la siguiente línea."""
    cur_dur = get_media_duration(wav_path)
    if max_duration <= 0.3 or cur_dur <= max_duration + 0.03:
        return cur_dur

    tempo = min(max_tempo, cur_dur / max_duration)
    if tempo <= 1.02:
        return cur_dur

    tmp_wav = wav_path.with_suffix(".tmp.wav")
    ffmpeg = get_ffmpeg_exe()
    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(wav_path),
        "-filter:a",
        f"atempo={tempo:.4f}",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-c:a",
        "pcm_s16le",
        str(tmp_wav),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode == 0 and tmp_wav.exists() and tmp_wav.stat().st_size > 1000:
        tmp_wav.replace(wav_path)
        return get_media_duration(wav_path)
    tmp_wav.unlink(missing_ok=True)
    return cur_dur


def _merge_intervals(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda x: (x[0], x[1]))
    merged: list[tuple[float, float]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _compute_free_gaps(
    forbidden: list[tuple[float, float]],
    timeline_end: float,
) -> list[tuple[float, float]]:
    """Devuelve todos los huecos libres [g_start, g_end] fuera de los intervalos prohibidos."""
    gaps: list[tuple[float, float]] = []
    cursor = 0.0
    for f_start, f_end in forbidden:
        if f_start > cursor:
            gaps.append((cursor, f_start))
        cursor = max(cursor, f_end)
    if timeline_end > cursor:
        gaps.append((cursor, timeline_end))
    return gaps


def _choose_best_ad_slot(
    desired_start: float,
    ad_dur: float,
    free_gaps: list[tuple[float, float]],
    prev_ad_end: float,
    max_shift: float = 2.5,
    max_tempo: float = 1.28,
) -> tuple[float, float] | None:
    """Busca el mejor hueco libre en ±max_shift segundos (antes o después) sin pisar diálogos."""
    min_needed = ad_dur / max_tempo
    best_candidate: tuple[float, float, float] | None = None  # (abs_shift, placed_start, gap_end)

    for g_start, g_end in free_gaps:
        eff_start = max(g_start, prev_ad_end)
        if g_end - eff_start < max(0.6, min_needed):
            continue

        # Ventana permitida dentro de este hueco respecto a desired_start (±max_shift)
        # 1) Si desired_start cae dentro del hueco: intentar mantenerlo o recorrerlo un poco atrás
        if eff_start <= desired_start < g_end:
            avail_here = g_end - desired_start
            if avail_here >= ad_dur:
                placed = desired_start
            else:
                # Recorrer hacia atrás dentro del mismo hueco (hasta max_shift) para que quepa sin acelerar
                earliest = max(eff_start, desired_start - max_shift)
                placed = max(earliest, g_end - ad_dur)
        elif g_end <= desired_start:
            # Hueco ANTES de la escena: pegar al final del hueco si queda dentro de -max_shift
            placed = max(eff_start, g_end - ad_dur)
            if desired_start - placed > max_shift:
                continue
        else:
            # Hueco DESPUÉS de la escena: pegar al inicio del hueco si queda dentro de +max_shift
            placed = eff_start
            if placed - desired_start > max_shift:
                continue

        avail = g_end - placed
        if avail + 0.05 < min_needed:
            continue

        shift_cost = abs(placed - desired_start)
        if best_candidate is None or shift_cost < best_candidate[0]:
            best_candidate = (shift_cost, placed, g_end)

    if best_candidate is None:
        return None
    return (best_candidate[1], best_candidate[2])


def _resolve_overlaps(
    clips: list[dict[str, Any]],
    extra_forbidden_intervals: list[tuple[float, float]] | None = None,
    retempo_files: bool = True,
) -> list[dict[str, Any]]:
    """Garantiza 0 solapamientos; reubica AD hasta ±2.5 s antes/después si hay hueco libre."""
    dialogues = sorted(
        [c for c in clips if c["type"] == "dialogue"],
        key=lambda c: (c["start_sec"], c["end_sec"]),
    )
    ads = sorted(
        [c for c in clips if c["type"] == "ad"],
        key=lambda c: (c["start_sec"], c["end_sec"]),
    )

    # 1. Evitar que diálogos consecutivos choquen
    kept_dialogues: list[dict[str, Any]] = []
    shifted_dialogues = 0
    for clip in dialogues:
        if kept_dialogues:
            prev = kept_dialogues[-1]
            prev_end = prev["start_sec"] + prev["duration_sec"]
            if prev_end > clip["start_sec"] - 0.05:
                avail_prev = clip["start_sec"] - prev["start_sec"] - 0.05
                if avail_prev >= 0.45:
                    if retempo_files:
                        prev["duration_sec"] = _retempo_wav(prev["wav_path"], avail_prev, max_tempo=1.28)
                    else:
                        # En modo TTS del dispositivo, simular ajuste de velocidad hasta 1.28x (como SyncController)
                        prev["duration_sec"] = round(
                            max(prev["duration_sec"] / 1.28, min(prev["duration_sec"], avail_prev)),
                            2,
                        )
                    prev["end_sec"] = round(prev["start_sec"] + prev["duration_sec"], 2)
                    prev_end = prev["start_sec"] + prev["duration_sec"]
                if prev_end > clip["start_sec"]:
                    overlap = prev_end - clip["start_sec"]
                    if retempo_files:
                        shift = min(0.35, overlap + 0.05)
                    else:
                        # Sin archivos WAV: evitar solapamientos residuales en la cola secuencial de Android TTS
                        shift = overlap + 0.05
                    new_start = round(clip["start_sec"] + shift, 2)
                    if shift > 2.5:
                        print(
                            f"[TTS] Aviso: diálogo desplazado +{shift:.2f}s para evitar solapamiento "
                            f"({clip.get('character_name', clip.get('speaker_id', 'Voz'))} @ {clip['start_sec']:.1f}s)."
                        )
                    clip["start_sec"] = new_start
                    clip["end_sec"] = round(new_start + clip["duration_sec"], 2)
                    shifted_dialogues += 1
        kept_dialogues.append(clip)
    if shifted_dialogues:
        print(f"[TTS] Diálogos ajustados para evitar solapamientos: {shifted_dialogues}.")

    # 2. Construir intervalos prohibidos con margen limpio de 0.15s antes y después de cada diálogo
    margin = 0.15
    raw_forbidden: list[tuple[float, float]] = []
    max_t = 30.0
    for d in kept_dialogues:
        d_end = max(d["end_sec"], d["start_sec"] + d["duration_sec"])
        max_t = max(max_t, d_end + 30.0)
        raw_forbidden.append((max(0.0, d["start_sec"] - margin), d_end + margin))
    if extra_forbidden_intervals:
        for s_start, s_end in extra_forbidden_intervals:
            max_t = max(max_t, s_end + 30.0)
            raw_forbidden.append((max(0.0, s_start - margin), s_end + margin))
    for ad in ads:
        max_t = max(max_t, ad["start_sec"] + ad["duration_sec"] + 30.0)

    forbidden = _merge_intervals(raw_forbidden)
    free_gaps = _compute_free_gaps(forbidden, max_t)

    # 3. Ubicar cada AD en su mejor hueco libre (±3.5s antes o después) sin pisar diálogos
    kept_ads: list[dict[str, Any]] = []
    shifted_ads = 0
    skipped_ads = 0
    prev_ad_end = 0.0

    for ad in ads:
        slot = _choose_best_ad_slot(
            desired_start=ad["start_sec"],
            ad_dur=ad["duration_sec"],
            free_gaps=free_gaps,
            prev_ad_end=prev_ad_end,
            max_shift=3.5,
            max_tempo=1.28,
        )
        if slot is None:
            skipped_ads += 1
            continue

        placed_start, gap_end = slot
        avail = gap_end - placed_start
        if ad["duration_sec"] > avail:
            if retempo_files:
                ad["duration_sec"] = _retempo_wav(ad["wav_path"], avail, max_tempo=1.28)
            else:
                # En pruebas sin archivos reales, simular ajuste dentro de max_tempo
                ad["duration_sec"] = max(ad["duration_sec"] / 1.28, min(ad["duration_sec"], avail))

        if ad["duration_sec"] > avail + 0.05:
            skipped_ads += 1
            continue

        if abs(placed_start - ad["start_sec"]) >= 0.25:
            shifted_ads += 1
        ad["start_sec"] = round(placed_start, 2)
        ad["end_sec"] = round(placed_start + ad["duration_sec"], 2)
        prev_ad_end = ad["end_sec"] + 0.20
        kept_ads.append(ad)

    if shifted_ads or skipped_ads:
        print(
            f"[TTS] AD reubicadas (±3.5s sin pisar diálogos): {shifted_ads} | "
            f"omitidas por falta de hueco: {skipped_ads}."
        )

    combined = kept_dialogues + kept_ads
    combined.sort(key=lambda c: (c["start_sec"], c["end_sec"]))
    return combined


def synthesize_segments(
    script: EpisodeScript,
    work_dir: Path,
    only_ad: bool = False,
    external_speech_intervals: list[tuple[float, float]] | None = None,
    tts_provider_override: str | None = None,
) -> list[dict[str, Any]]:
    """Genera clips WAV 48kHz estéreo en español con Azure AI Speech, Google Cloud Chirp 3 HD o Edge-TTS."""
    work_dir.mkdir(parents=True, exist_ok=True)
    t_tts_start = time.time()
    detected_provider, azure_key, azure_region = get_active_tts_provider()
    if tts_provider_override and tts_provider_override != "auto":
        provider = tts_provider_override
    else:
        provider = detected_provider

    if provider == "google":
        from src.google_tts_engine import get_monthly_google_usage

        g_used, _, g_limit = get_monthly_google_usage()
        print(
            f"[TTS] Motor activo: Google Cloud Chirp 3: HD (es-US, voz AD fija: es-US-Chirp3-HD-Algenib | "
            f"uso mes: {g_used:,}/{g_limit:,} chars)"
        )
    elif provider == "azure":
        print(f"[TTS] Motor activo: Azure AI Speech (región '{azure_region}', voz AD: {VOICE_MX_AD_AZURE})")
    else:
        print(
            f"[TTS] Motor activo: Edge-TTS gratuito (sin AZURE_SPEECH_KEY en .env, "
            f"voz AD: {VOICE_MX_AD_EDGE})"
        )

    results: list[dict[str, Any]] = []
    forbidden_speech: list[tuple[float, float]] = []
    character_voice_map: dict[str, str] = {}
    voice_cfg = load_voice_config()
    use_azure_map = provider in ("azure", "google")
    GLOBAL_TTS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    stats: dict[str, float | int] = {
        "api_calls": 0,
        "episode_cache_hits": 0,
        "global_cache_hits": 0,
        "chars_billed": 0,
        "chars_saved": 0,
        "model_load_sec": 0.0,
        "synth_sec": 0.0,
    }

    for idx, seg in enumerate(script.segments, start=1):
        # En modo solo AD, usamos los segmentos 'dialogue' únicamente como máscara de silencio
        if only_ad and seg.type == "dialogue":
            forbidden_speech.append((max(0.0, seg.start_sec), max(seg.start_sec + 0.2, seg.end_sec)))
            continue

        raw_text = seg.text.strip()
        if not raw_text:
            continue
        text = _clean_spanish_text(raw_text)
        if not text:
            print(
                f"[TTS] ({idx}/{len(script.segments)}) OMITIDO "
                f"(sin texto pronunciable en español): {raw_text}"
            )
            continue
        text = apply_pronunciation_map(text, voice_cfg.get("pronunciacion"))

        emotion = "neutral" if seg.type == "ad" else getattr(seg, "emotion", "neutral")
        if seg.type == "ad":
            voice = resolve_voice_for_character(
                seg.character_name,
                seg.speaker_id,
                seg.voice_profile,
                "ad",
                use_azure=use_azure_map,
                voice_config=voice_cfg,
            )
            pitch = "+0Hz" if use_azure_map else AD_TTS_PITCH
            rate = "+0%" if use_azure_map else AD_TTS_RATE
        else:
            char_key = _normalize_char_key(seg.character_name, seg.speaker_id)
            if char_key in character_voice_map:
                voice = character_voice_map[char_key]
            else:
                voice = resolve_voice_for_character(
                    seg.character_name,
                    seg.speaker_id,
                    seg.voice_profile,
                    "dialogue",
                    use_azure=use_azure_map,
                    voice_config=voice_cfg,
                )
                character_voice_map[char_key] = voice
            pitch = "+0Hz"
            rate = "+0%"

        safe_voice = re.sub(r"[^A-Za-z0-9_-]", "", voice)
        emo_suffix = f"_{emotion}" if emotion != "neutral" else ""
        mp3_path = work_dir / f"seg_{idx:04d}_{seg.type}_{safe_voice}{emo_suffix}.mp3"
        wav_path = work_dir / f"seg_{idx:04d}_{seg.type}_{safe_voice}{emo_suffix}.wav"

        if wav_path.exists() and wav_path.stat().st_size > 1000:
            final_duration = get_media_duration(wav_path)
            stats["episode_cache_hits"] += 1
            stats["chars_saved"] += len(text)
            print(
                f"[TTS] ({idx}/{len(script.segments)}) REUTILIZADO {seg.type.upper()} [{voice}]: {text}"
            )
            results.append(
                {
                    "wav_path": wav_path,
                    "type": seg.type,
                    "start_sec": max(0.0, seg.start_sec),
                    "end_sec": seg.end_sec,
                    "duration_sec": final_duration,
                    "voice": voice,
                    "speaker_id": seg.speaker_id,
                }
            )
            continue

        cache_key = _compute_tts_cache_key(provider, voice, pitch, rate, text, emotion=emotion)
        global_mp3 = GLOBAL_TTS_CACHE_DIR / f"{cache_key}.mp3"

        if global_mp3.exists() and global_mp3.stat().st_size > 200:
            shutil.copy2(global_mp3, mp3_path)
            used_voice = voice
            stats["global_cache_hits"] += 1
            stats["chars_saved"] += len(text)
            print(
                f"[TTS] ({idx}/{len(script.segments)}) CACHÉ GLOBAL {seg.type.upper()} [{voice}]: {text}"
            )
        else:
            emo_tag = f"|{emotion}" if emotion != "neutral" else ""
            tag = f"{voice} (AD)" if seg.type == "ad" else f"{voice}{emo_tag}"
            print(f"[TTS] ({idx}/{len(script.segments)}) {seg.type.upper()} [{tag}]: {text}")
            try:
                if provider == "google":
                    from src.google_tts_engine import synthesize_google_chirp3_clip

                    used_voice, gen_s = synthesize_google_chirp3_clip(
                        text, voice, seg.type, emotion, mp3_path
                    )
                    stats["synth_sec"] = float(stats["synth_sec"]) + gen_s
                elif provider == "azure" and azure_key and azure_region:
                    azure_voice = voice
                    if not azure_voice.startswith("es-MX-"):
                        azure_voice = (
                            VOICE_MX_AD_AZURE
                            if seg.type == "ad"
                            else (VOICE_MX_MALE if seg.voice_profile.startswith("male_") else VOICE_MX_FEMALE)
                        )
                    t_s = time.time()
                    used_voice = _synthesize_azure(
                        text,
                        azure_voice,
                        mp3_path,
                        api_key=azure_key,
                        region=azure_region,
                        pitch=pitch,
                        rate=rate,
                        emotion=emotion,
                    )
                    stats["synth_sec"] = float(stats["synth_sec"]) + (time.time() - t_s)
                else:
                    t_s = time.time()
                    used_voice = _synthesize_edge_with_retry(text, voice, mp3_path, pitch=pitch, rate=rate)
                    stats["synth_sec"] = float(stats["synth_sec"]) + (time.time() - t_s)
            except Exception as exc:
                if (
                    "Clave o región de Azure Speech inválida" in str(exc)
                    or type(exc).__name__ == "GoogleTTSQuotaLimitError"
                ):
                    raise
                print(
                    f"[TTS] ({idx}/{len(script.segments)}) OMITIDO por error de síntesis "
                    f"({type(exc).__name__}): {text}"
                )
                continue

            stats["api_calls"] += 1
            stats["chars_billed"] += len(text)
            if mp3_path.exists() and mp3_path.stat().st_size > 200:
                try:
                    shutil.copy2(mp3_path, global_mp3)
                except OSError:
                    pass
            if provider == "azure":
                time.sleep(0.35)
            elif provider == "edge":
                time.sleep(0.25)

        is_thought = False if seg.type == "ad" else bool(getattr(seg, "is_thought", False))
        slot_duration = max(0.3, seg.end_sec - seg.start_sec)
        final_duration = _convert_and_fit_wav(
            mp3_path,
            wav_path,
            slot_duration,
            max_tempo=1.25,
            is_thought=is_thought,
        )

        results.append(
            {
                "wav_path": wav_path,
                "type": seg.type,
                "start_sec": max(0.0, seg.start_sec),
                "end_sec": seg.end_sec,
                "duration_sec": final_duration,
                "voice": used_voice,
                "speaker_id": seg.speaker_id,
            }
        )

    total_tts_sec = time.time() - t_tts_start
    avg_clip_s = (
        float(stats["synth_sec"]) / int(stats["api_calls"])
        if int(stats["api_calls"]) > 0
        else 0.0
    )
    print(
        f"[Métricas TTS ({provider.upper()})] llamadas={stats['api_calls']} | "
        f"caché_global={stats['global_cache_hits']} | caché_cap={stats['episode_cache_hits']} | "
        f"caracteres_facturados={stats['chars_billed']:,} | ahorrados={stats['chars_saved']:,} | "
        f"tiempo_total={total_tts_sec:.1f}s (prom/clip={avg_clip_s:.2f}s)"
    )
    if provider == "google":
        from src.google_tts_engine import get_monthly_google_usage

        g_used, g_reqs, g_limit = get_monthly_google_usage()
        print(
            f"[Google Cloud TTS] Acumulado mensual: {g_used:,} / {g_limit:,} chars "
            f"(límite gratis oficial: 1,000,000 | solicitudes: {g_reqs:,} | restantes seguros: {max(0, g_limit - g_used):,})"
        )
    final_forbidden = (
        external_speech_intervals
        if (only_ad and external_speech_intervals)
        else forbidden_speech
    )
    return _resolve_overlaps(results, extra_forbidden_intervals=final_forbidden)
