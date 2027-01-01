"""Exportador de paquetes ligeros de superposición (.opus + manifest.json) para la app Android."""

from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from src.media import get_ffmpeg_exe

_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def extract_youtube_video_id(url: str) -> str | None:
    """Extrae el ID de 11 caracteres de enlaces estándar, youtu.be, shorts o embed."""
    if not url:
        return None
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    path_parts = [p for p in parsed.path.split("/") if p]

    candidate: str | None = None
    if host in ("youtu.be", "www.youtu.be") and path_parts:
        candidate = path_parts[0]
    elif "youtube.com" in host:
        if parsed.path == "/watch":
            candidate = (parse_qs(parsed.query).get("v") or [None])[0]
        elif len(path_parts) >= 2 and path_parts[0] in ("shorts", "embed", "live", "v"):
            candidate = path_parts[1]

    if candidate and _YT_ID_RE.match(candidate):
        return candidate
    return None


def encode_voice_track_for_overlay(
    input_wav: Path,
    output_stem_path: Path,
    bitrate: str = "48k",
) -> tuple[Path, str]:
    """Normaliza a -16 LUFS y codifica la pista solo-voz en Opus ligero (o AAC .m4a como respaldo)."""
    output_stem_path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = get_ffmpeg_exe()

    opus_path = output_stem_path.with_suffix(".opus")
    cmd_opus = [
        ffmpeg,
        "-y",
        "-nostdin",
        "-i",
        str(input_wav),
        "-af",
        "loudnorm=I=-16:TP=-1.5:LRA=11",
        "-ac",
        "1",
        "-ar",
        "48000",
        "-c:a",
        "libopus",
        "-b:a",
        bitrate,
        "-vbr",
        "on",
        "-application",
        "voip",
        str(opus_path),
    ]
    proc = subprocess.run(cmd_opus, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode == 0 and opus_path.exists() and opus_path.stat().st_size > 200:
        return opus_path, "opus"

    opus_path.unlink(missing_ok=True)
    m4a_path = output_stem_path.with_suffix(".m4a")
    cmd_aac = [
        ffmpeg,
        "-y",
        "-nostdin",
        "-i",
        str(input_wav),
        "-af",
        "loudnorm=I=-16:TP=-1.5:LRA=11",
        "-ac",
        "1",
        "-ar",
        "48000",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-movflags",
        "+faststart",
        str(m4a_path),
    ]
    proc2 = subprocess.run(cmd_aac, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc2.returncode != 0 or not m4a_path.exists():
        raise RuntimeError(
            f"No se pudo codificar pista overlay {output_stem_path}:\n{proc2.stderr[-800:]}"
        )
    return m4a_path, "aac"


def build_ducking_regions(
    clips: list[dict[str, Any]],
    merge_gap_sec: float = 0.35,
    pad_before_sec: float = 0.10,
    pad_after_sec: float = 0.15,
) -> list[dict[str, Any]]:
    """Construye zonas de atenuación (ducking) fusionando segmentos cercanos para evitar saltos de volumen."""
    raw_regions: list[dict[str, Any]] = []
    for clip in clips:
        start = max(0.0, float(clip.get("start_sec", 0.0)) - pad_before_sec)
        dur = float(clip.get("duration_sec", 0.0))
        if dur <= 0.0:
            end_val = float(clip.get("end_sec", start + 1.0))
            end = max(start + 0.2, end_val + pad_after_sec)
        else:
            end = start + dur + pad_before_sec + pad_after_sec

        ctype = str(clip.get("type") or "dialogue")
        target_vol = 0.20 if ctype == "ad" else 0.12
        raw_regions.append(
            {
                "start": round(start, 2),
                "end": round(end, 2),
                "target_volume": target_vol,
                "type": ctype,
            }
        )

    raw_regions.sort(key=lambda r: r["start"])
    if not raw_regions:
        return []

    merged: list[dict[str, Any]] = [raw_regions[0]]
    for reg in raw_regions[1:]:
        prev = merged[-1]
        if reg["start"] <= prev["end"] + merge_gap_sec:
            prev["end"] = round(max(prev["end"], reg["end"]), 2)
            prev["target_volume"] = min(prev["target_volume"], reg["target_volume"])
            if prev["type"] != reg["type"]:
                prev["type"] = "both"
        else:
            merged.append(reg)
    return merged


def export_overlay_package(
    overlay_dir: Path,
    *,
    raw_input: str,
    title: str,
    duration_sec: float,
    mode: str,
    script: Any,
    voice_wavs: dict[str, Path],
    clips_by_track: dict[str, list[dict[str, Any]]],
    source_url_override: str | None = None,
    video_id_override: str | None = None,
    identification: dict[str, Any] | None = None,
) -> Path:
    """Exporta un paquete ligero (manifest.json + pistas .opus) sin incluir el video original ni rutas locales."""
    overlay_dir.mkdir(parents=True, exist_ok=True)

    candidate_url = (source_url_override or "").strip()
    if not candidate_url and raw_input.startswith(("http://", "https://")):
        candidate_url = raw_input.strip()
    # Nunca exponer rutas absolutas del servidor en manifest.json
    effective_url = candidate_url if candidate_url.startswith(("http://", "https://")) else ""

    yt_id = extract_youtube_video_id(effective_url) if effective_url else None
    clean_override = (video_id_override or "").strip()
    if yt_id:
        source_type = "youtube"
        video_id = clean_override or yt_id
    elif effective_url:
        source_type = "url"
        video_id = clean_override or re.sub(r"[^A-Za-z0-9_-]+", "_", title)[:48]
    else:
        source_type = "local"
        video_id = clean_override or re.sub(r"[^A-Za-z0-9_-]+", "_", title)[:48]

    tracks_meta: dict[str, dict[str, Any]] = {}
    ducking_by_track: dict[str, list[dict[str, Any]]] = {}

    for track_key, wav_path in voice_wavs.items():
        if not wav_path.exists():
            continue
        encoded_path, codec = encode_voice_track_for_overlay(
            wav_path,
            overlay_dir / f"track_{track_key}",
        )
        tracks_meta[track_key] = {
            "file": encoded_path.name,
            "codec": codec,
            "size_bytes": encoded_path.stat().st_size,
        }
        ducking_by_track[track_key] = build_ducking_regions(clips_by_track.get(track_key, []))

    # Lista ligera de segmentos para navegación accesible con TalkBack
    segments_summary: list[dict[str, Any]] = []
    for seg in getattr(script, "segments", []) or []:
        text = (getattr(seg, "text", "") or "").strip()
        if not text or text == "...":
            continue
        segments_summary.append(
            {
                "type": getattr(seg, "type", "dialogue"),
                "start_sec": round(float(getattr(seg, "start_sec", 0.0)), 2),
                "end_sec": round(float(getattr(seg, "end_sec", 0.0)), 2),
                "character_name": getattr(seg, "character_name", ""),
                "voice_profile": getattr(seg, "voice_profile", "narrator_ad" if getattr(seg, "type", "") == "ad" else "female_young"),
                "emotion": getattr(seg, "emotion", "neutral"),
                "is_thought": bool(getattr(seg, "is_thought", False)),
                "text": text,
            }
        )

    default_track = (
        "dub_ad"
        if "dub_ad" in tracks_meta
        else (next(iter(tracks_meta)) if tracks_meta else f"tts_{mode}" if mode != "both" else "tts_dub_ad")
    )
    # Si no hubo pistas .opus (modo TTS ilimitado del dispositivo), construir ducking desde los segmentos
    if not ducking_by_track and segments_summary:
        ducking_by_track["tts_dub_ad"] = build_ducking_regions(segments_summary)
        ducking_by_track["tts_ad"] = build_ducking_regions([s for s in segments_summary if s["type"] == "ad"])
        ducking_by_track["tts_dub"] = build_ducking_regions([s for s in segments_summary if s["type"] == "dialogue"])

    summary_text = (getattr(script, "summary", "") or "").strip()

    manifest: dict[str, Any] = {
        "schema_version": 1,
        "source_type": source_type,
        "source_url": effective_url or None,
        "video_id": video_id,
        "title": title,
        "summary": summary_text,
        "duration_sec": round(float(duration_sec), 2),
        "language": "es-MX",
        "mode": mode,
        "default_track": default_track,
        "tracks": tracks_meta,
        "ducking_regions": ducking_by_track.get(default_track, []),
        "ducking_by_track": ducking_by_track,
        "segments": segments_summary,
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    if identification is not None:
        manifest["identification"] = identification

    manifest_path = overlay_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest_path
