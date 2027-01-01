"""Herramientas 100% locales de audio: Silero VAD (pausas exactas) y Whisper local (CTranslate2 INT8)."""

from __future__ import annotations

import gc
import os
import subprocess
import time
from pathlib import Path

import numpy as np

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


def _windowed_vad(stream, detect):
    """Own 30 s per call with 2 s of context on either side, in samples."""
    rate = 16000
    step, pad = 30 * rate, 2 * rate
    left = b""
    block = stream.read((step + pad) * 4)
    if not block:
        raise RuntimeError("FFmpeg returned no audio")
    pos = 0
    result = []
    while block:
        if len(block) % 4:
            raise RuntimeError("Incomplete float32 sample")
        audio = np.frombuffer(left + block, dtype="<f4")
        origin = pos - len(left) // 4
        stop = pos + min(step, len(block) // 4)
        for item in detect(audio):
            start = max(pos, origin + item["start"])
            end = min(stop, origin + item["end"])
            if end <= start:
                continue
            if result and start <= result[-1]["end"]:
                result[-1]["end"] = max(result[-1]["end"], end)
            else:
                result.append({"start": start, "end": end})
        if len(block) <= step * 4:
            break
        left = block[(step - pad) * 4:step * 4]
        block = block[step * 4:] + stream.read(step * 4)
        pos = stop
    return result


def _stream_vad(media_path, detect):
    cmd = [get_ffmpeg_exe(), "-nostdin", "-loglevel", "error", "-threads", "1",
           "-i", str(media_path), "-map", "0:a:0", "-ac", "1", "-ar", "16000",
           "-f", "f32le", "pipe:1"]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            chunks = _windowed_vad(proc.stdout, detect)
            if proc.wait(timeout=10):
                raise RuntimeError("FFmpeg failed during speech detection")
            return chunks
        finally:
            if proc.poll() is None:
                proc.kill()


def detect_speech_intervals_vad(
    media_path: Path,
    threshold: float = 0.50,
    min_speech_ms: int = 250,
    min_silence_ms: int = 450,
    speech_pad_ms: int = 120,
) -> list[tuple[float, float]]:
    """Detecta localmente con Silero VAD los intervalos exactos donde hay voz humana real."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    t0 = time.time()
    vad_opts = VadOptions(
        threshold=threshold,
        min_speech_duration_ms=min_speech_ms,
        min_silence_duration_ms=min_silence_ms,
        speech_pad_ms=speech_pad_ms,
    )
    def detect(audio):
        return get_speech_timestamps(audio, vad_options=vad_opts, sampling_rate=16000)

    if os.getenv("SONORA_LOW_MEMORY", "").lower() in {"1", "true", "yes", "on"}:
        chunks = _stream_vad(media_path, detect)
    else:
        chunks = detect(_decode_audio_ffmpeg_16k(media_path))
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
    """Transcribe localmente con faster-whisper (INT8 CPU) + Silero VAD con límites de memoria configurables."""
    from faster_whisper import WhisperModel

    low_mem = (os.getenv("SONORA_LOW_MEMORY") or "0").strip().lower() in {"1", "true", "yes"}
    raw_max_dur = (os.getenv("SONORA_MAX_WHISPER_DURATION_SEC") or ("300" if low_mem else "0")).strip()
    try:
        max_dur_sec = float(raw_max_dur)
    except ValueError:
        max_dur_sec = 300.0 if low_mem else 0.0

    t0 = time.time()
    audio = _decode_audio_ffmpeg_16k(media_path)
    duration_sec = len(audio) / 16000.0
    if max_dur_sec > 0 and duration_sec > max_dur_sec:
        del audio
        gc.collect()
        raise RuntimeError(
            f"[Whisper local] Duración ({duration_sec:.0f}s) excede el límite seguro de memoria "
            f"({max_dur_sec:.0f}s en SONORA_MAX_WHISPER_DURATION_SEC)."
        )

    effective_model = (os.getenv("SONORA_WHISPER_MODEL") or "").strip() or (
        "tiny" if (low_mem and model_size == "small") else model_size
    )
    print(f"[Whisper local] Cargando modelo '{effective_model}' (INT8 CPU + VAD, low_mem={low_mem})...")
    model = None
    try:
        model = WhisperModel(effective_model, device="cpu", compute_type="int8")
        segments_iter, info = model.transcribe(
            audio,
            language=language,
            vad_filter=True,
            beam_size=1 if low_mem else 3,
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
    finally:
        del audio
        if model is not None:
            del model
        gc.collect()
