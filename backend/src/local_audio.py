"""Herramientas 100% locales de audio: Silero VAD (pausas exactas) y Whisper local (CTranslate2 INT8)."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import numpy as np
from faster_whisper import WhisperModel
from faster_whisper.vad import VadOptions, get_speech_timestamps

from src.media import get_ffmpeg_exe


def _decode_audio_ffmpeg_16k(media_path: Path) -> np.ndarray:
    """Decodifica la pista principal (0:a:0) a float32 mono 16 kHz vía FFmpeg (sin depender de PyAV)."""
    ffmpeg = get_ffmpeg_exe()
    cmd = [
        ffmpeg,
        "-nostdin",
        "-i",
        str(media_path),
        "-map",
        "0:a:0",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-f",
        "f32le",
        "-loglevel",
        "error",
        "pipe:1",
    ]
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0 or not proc.stdout:
        err = proc.stderr.decode("utf-8", errors="replace")[-500:]
        raise RuntimeError(f"FFmpeg no pudo extraer audio 16 kHz de {media_path}: {err}")
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()


def detect_speech_intervals_vad(
    media_path: Path,
    threshold: float = 0.50,
    min_speech_ms: int = 250,
    min_silence_ms: int = 450,
    speech_pad_ms: int = 120,
) -> list[tuple[float, float]]:
    """Detecta localmente con Silero VAD los intervalos exactos donde hay voz humana real."""
    t0 = time.time()
    audio = _decode_audio_ffmpeg_16k(media_path)
    vad_opts = VadOptions(
        threshold=threshold,
        min_speech_duration_ms=min_speech_ms,
        min_silence_duration_ms=min_silence_ms,
        speech_pad_ms=speech_pad_ms,
    )
    chunks = get_speech_timestamps(audio, vad_options=vad_opts, sampling_rate=16000)
    intervals = [
        (round(c["start"] / 16000.0, 2), round(c["end"] / 16000.0, 2))
        for c in chunks
        if c["end"] > c["start"]
    ]
    print(
        f"[VAD local] Silero VAD detectó {len(intervals)} intervalos de voz real "
        f"en {time.time() - t0:.2f}s."
    )
    return intervals


def transcribe_local_whisper(
    media_path: Path,
    model_size: str = "small",
    language: str | None = "ja",
) -> list[tuple[float, float, str]]:
    """Transcribe localmente con faster-whisper (INT8 CPU) + Silero VAD para videos sin subtítulos."""
    t0 = time.time()
    print(f"[Whisper local] Cargando modelo '{model_size}' (INT8 CPU + VAD)...")
    audio = _decode_audio_ffmpeg_16k(media_path)
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    segments_iter, info = model.transcribe(
        audio,
        language=language,
        vad_filter=True,
        beam_size=3,
    )
    results: list[tuple[float, float, str]] = []
    for seg in segments_iter:
        txt = seg.text.strip()
        if txt:
            results.append((round(seg.start, 2), round(seg.end, 2), txt))
    print(
        f"[Whisper local] Transcritos {len(results)} segmentos "
        f"(idioma={info.language}) en {time.time() - t0:.1f}s."
    )
    return results
