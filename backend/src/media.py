"""Utilidades multimedia basadas en FFmpeg/ffprobe y yt-dlp (optimizado para Linux/Render y Windows)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

import imageio_ffmpeg

from src.mem_diag import log_memory_snapshot
from src.pot_provider import (
    classify_ytdlp_error,
    get_ytdlp_pot_args,
    log_ytdlp_diagnostic,
)

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_START_TIME_RE = re.compile(r"start:\s*(-?\d+(?:\.\d+)?)")
_VIDEO_STREAM_RE = re.compile(
    r"Stream #\d+:\d+.*:\s*Video:\s*([A-Za-z0-9_]+)(?:\s*\(([^)]+)\))?,\s*([a-z0-9_]+)?.*?(\d{2,5})x(\d{2,5}).*?(\d+(?:\.\d+)?)\s*(?:fps|tbr)",
    re.IGNORECASE,
)
_AUDIO_STREAM_RE = re.compile(
    r"Stream #\d+:\d+(?:\(([^)]+)\))?.*:\s*Audio:\s*([A-Za-z0-9_]+).*?(\d+)\s*Hz,\s*([^,]+)",
    re.IGNORECASE,
)

_LINUX_FONT_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "/usr/share/fonts/opentype/noto/NotoSans-Regular.ttf",
)
_WINDOWS_FONT_CANDIDATES: tuple[str, ...] = (
    "C:/Windows/Fonts/arial.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
)


class MediaErrorCode(str, Enum):
    FFMPEG_MISSING = "ffmpeg_missing"
    FFPROBE_MISSING = "ffprobe_missing"
    CORRUPT_FILE = "corrupt_file"
    UNSUPPORTED_CODEC = "unsupported_codec"
    NO_AUDIO = "no_audio"
    TIMESTAMP_ANOMALY = "timestamp_anomaly"
    INSUFFICIENT_SPACE = "insufficient_space"
    TIMEOUT = "timeout"
    REENCODE_FAILED = "reencode_failed"
    POST_VALIDATION_FAILED = "post_validation_failed"


class MediaProcessingError(RuntimeError):
    """Error multimedia estructurado con código diagnóstico explícito."""

    def __init__(self, code: MediaErrorCode, message: str, *, exit_code: int | None = None) -> None:
        super().__init__(f"[{code.value}] {message}")
        self.code = code
        self.exit_code = exit_code


class MediaClassification(str, Enum):
    COMPATIBLE_PROXY = "compatible_proxy"
    PARTIALLY_COMPATIBLE_PROXY = "partially_compatible_proxy"
    ORIGINAL_VIDEO = "original_video"
    NO_VIDEO = "no_video"
    NO_AUDIO = "no_audio"
    CORRUPT = "corrupt"
    INCOMPLETE_METADATA = "incomplete_metadata"
    ANOMALOUS_TIMESTAMPS = "anomalous_timestamps"


@dataclass
class VideoStreamInfo:
    codec_name: str = ""
    profile: str = ""
    width: int = 0
    height: int = 0
    pix_fmt: str = ""
    avg_fps: float = 0.0
    nominal_fps: float = 0.0
    duration_sec: float | None = None
    time_base: str = ""
    start_time: float = 0.0
    nb_frames: int | None = None


@dataclass
class AudioStreamInfo:
    index: int = 0
    codec_name: str = ""
    sample_rate: int = 0
    channels: int = 0
    duration_sec: float | None = None
    start_time: float = 0.0
    language: str = ""


@dataclass
class MediaInspection:
    path: str
    probe_tool: str = "none"
    probe_ms: float = 0.0
    format_name: str = ""
    duration_sec: float | None = None
    size_bytes: int = 0
    container_start_time: float = 0.0
    video: VideoStreamInfo | None = None
    audio_streams: list[AudioStreamInfo] = field(default_factory=list)
    classification: MediaClassification = MediaClassification.CORRUPT
    reasons: list[str] = field(default_factory=list)

    @property
    def has_audio(self) -> bool:
        return len(self.audio_streams) > 0

    @property
    def primary_audio(self) -> AudioStreamInfo | None:
        return self.audio_streams[0] if self.audio_streams else None


@dataclass
class MediaPrepDiagnostics:
    input_name: str
    classification: str
    route_chosen: str
    reason: str
    ffprobe_ms: float = 0.0
    ffmpeg_ms: float = 0.0
    input_duration_sec: float | None = None
    output_duration_sec: float | None = None
    input_size_bytes: int = 0
    output_size_bytes: int = 0
    exit_code: int = 0
    error_code: str | None = None


def _parse_ratio_fps(raw: str | None) -> float:
    text = (raw or "").strip()
    if not text or text in ("0/0", "N/A"):
        return 0.0
    if "/" in text:
        parts = text.split("/", 1)
        try:
            num = float(parts[0])
            den = float(parts[1])
            return round(num / den, 4) if den > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(text), 4)
    except ValueError:
        return 0.0


def _safe_float(val: Any) -> float | None:
    if val is None or val == "" or val == "N/A":
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _safe_int(val: Any) -> int | None:
    if val is None or val == "" or val == "N/A":
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def get_ffprobe_exe() -> str | None:
    """Devuelve la ruta de ffprobe si está instalado en el sistema (Linux/Render o Windows)."""
    env_bin = (os.getenv("SONORA_FFPROBE_BIN") or "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    return shutil.which("ffprobe")


def resolve_drawtext_font(*, platform_name: str | None = None) -> str | None:
    """Resuelve una fuente compatible con el sistema operativo actual (cero rutas Windows en Linux)."""
    plat = (platform_name or sys.platform).lower()
    env_font = (os.getenv("SONORA_DRAWTEXT_FONT") or "").strip()
    if env_font:
        if plat.startswith("linux") and (":\\" in env_font or env_font.lower().startswith("c:/")):
            return None
        if Path(env_font).is_file():
            return env_font
    candidates = _WINDOWS_FONT_CANDIDATES if plat.startswith("win") else _LINUX_FONT_CANDIDATES
    for cand in candidates:
        if Path(cand).is_file():
            return cand
    return None


def format_drawtext_fontfile(font_path: str) -> str:
    """Escapa una ruta de fuente para el filtro drawtext de FFmpeg."""
    norm = font_path.replace("\\", "/")
    if len(norm) >= 2 and norm[1] == ":":
        return norm[0] + "\\:" + norm[2:]
    return norm


def build_analysis_attempts(
    fps_str: str,
    *,
    platform_name: str | None = None,
    font_path: str | None = None,
    include_clock: bool = True,
) -> list[tuple[list[str], str, str]]:
    """Construye los intentos de FFmpeg según el entorno real (nunca d3d11va ni arial.ttf en Linux)."""
    plat = (platform_name or sys.platform).lower()
    is_windows = plat.startswith("win")
    vf_plain = f"fps={fps_str},scale=-2:480"
    eff_font = font_path if font_path is not None else (resolve_drawtext_font(platform_name=plat) if include_clock else None)

    vf_with_clock: str | None = None
    if include_clock and eff_font:
        escaped = format_drawtext_fontfile(eff_font)
        vf_with_clock = (
            f"fps={fps_str},scale=-2:480,"
            f"drawtext=fontfile='{escaped}':"
            "text='%{eif\\:floor(max(0,t)/60)\\:d\\:2}\\:%{eif\\:mod(floor(max(0,t)),60)\\:d\\:2}':"
            "box=1:boxcolor=black@0.75:fontcolor=white:fontsize=28:x=12:y=12"
        )

    attempts: list[tuple[list[str], str, str]] = []
    if is_windows and vf_with_clock:
        attempts.append((["-hwaccel", "d3d11va"], vf_with_clock, "Windows (d3d11va) + reloj"))
    if vf_with_clock:
        attempts.append(([], vf_with_clock, "CPU + reloj"))
    attempts.append(([], vf_plain, "CPU sin reloj"))
    return attempts


def inspect_media_file(
    path: Path,
    *,
    target_fps: float = 1.0,
    require_audio: bool = False,
    ffprobe_bin: str | None = None,
    ffmpeg_bin: str | None = None,
) -> MediaInspection:
    """Inspección multimedia centralizada (ffprobe JSON con respaldo determinista vía ffmpeg -i).

    Nunca determina compatibilidad por el nombre del archivo.
    """
    p = Path(path)
    t0 = time.monotonic()
    size_bytes = p.stat().st_size if p.is_file() else 0
    if not p.is_file() or size_bytes == 0:
        return MediaInspection(
            path=str(p),
            probe_tool="none",
            probe_ms=round((time.monotonic() - t0) * 1000.0, 2),
            size_bytes=size_bytes,
            classification=MediaClassification.CORRUPT,
            reasons=["archivo_inexistente_o_vacio"],
        )

    probe_exe = ffprobe_bin if ffprobe_bin is not None else get_ffprobe_exe()
    info = MediaInspection(path=str(p), size_bytes=size_bytes)

    if probe_exe:
        info.probe_tool = "ffprobe"
        try:
            proc = subprocess.run(
                [
                    probe_exe,
                    "-v",
                    "quiet",
                    "-print_format",
                    "json",
                    "-show_format",
                    "-show_streams",
                    str(p),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            info.probe_ms = round((time.monotonic() - t0) * 1000.0, 2)
            if proc.returncode != 0 or not proc.stdout.strip():
                info.classification = MediaClassification.CORRUPT
                info.reasons.append("ffprobe_error_o_salida_vacia")
                return info
            payload = json.loads(proc.stdout)
            _populate_from_ffprobe_json(info, payload)
        except FileNotFoundError as exc:
            raise MediaProcessingError(MediaErrorCode.FFPROBE_MISSING, "ffprobe no encontrado en el entorno.") from exc
        except subprocess.TimeoutExpired as exc:
            raise MediaProcessingError(MediaErrorCode.TIMEOUT, f"ffprobe excedió el tiempo límite al inspeccionar {p.name}.") from exc
        except Exception:
            info.probe_ms = round((time.monotonic() - t0) * 1000.0, 2)
            info.classification = MediaClassification.CORRUPT
            info.reasons.append("ffprobe_json_invalido")
            return info
    else:
        ff_exe = ffmpeg_bin or get_ffmpeg_exe()
        if not ff_exe or not Path(ff_exe).exists():
            raise MediaProcessingError(MediaErrorCode.FFMPEG_MISSING, "FFmpeg no encontrado en el entorno.")
        info.probe_tool = "ffmpeg_fallback"
        try:
            proc = subprocess.run(
                [ff_exe, "-hide_banner", "-i", str(p)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            info.probe_ms = round((time.monotonic() - t0) * 1000.0, 2)
            _populate_from_ffmpeg_stderr(info, proc.stderr, p)
        except FileNotFoundError as exc:
            raise MediaProcessingError(MediaErrorCode.FFMPEG_MISSING, "FFmpeg no encontrado en el entorno.") from exc
        except subprocess.TimeoutExpired as exc:
            raise MediaProcessingError(MediaErrorCode.TIMEOUT, f"FFmpeg excedió el tiempo límite al inspeccionar {p.name}.") from exc

    _classify_media_inspection(info, target_fps=target_fps, require_audio=require_audio)
    return info


def _populate_from_ffprobe_json(info: MediaInspection, payload: dict[str, Any]) -> None:
    fmt = payload.get("format") or {}
    info.format_name = str(fmt.get("format_name") or "").lower()
    info.duration_sec = _safe_float(fmt.get("duration"))
    info.container_start_time = _safe_float(fmt.get("start_time")) or 0.0

    for st in payload.get("streams") or []:
        ctype = str(st.get("codec_type") or "").lower()
        if ctype == "video" and info.video is None:
            info.video = VideoStreamInfo(
                codec_name=str(st.get("codec_name") or "").lower(),
                profile=str(st.get("profile") or ""),
                width=int(st.get("width") or 0),
                height=int(st.get("height") or 0),
                pix_fmt=str(st.get("pix_fmt") or "").lower(),
                avg_fps=_parse_ratio_fps(st.get("avg_frame_rate")),
                nominal_fps=_parse_ratio_fps(st.get("r_frame_rate")),
                duration_sec=_safe_float(st.get("duration")),
                time_base=str(st.get("time_base") or ""),
                start_time=_safe_float(st.get("start_time")) or 0.0,
                nb_frames=_safe_int(st.get("nb_frames")),
            )
        elif ctype == "audio":
            tags = st.get("tags") or {}
            info.audio_streams.append(
                AudioStreamInfo(
                    index=int(st.get("index") or len(info.audio_streams)),
                    codec_name=str(st.get("codec_name") or "").lower(),
                    sample_rate=_safe_int(st.get("sample_rate")) or 0,
                    channels=_safe_int(st.get("channels")) or 0,
                    duration_sec=_safe_float(st.get("duration")),
                    start_time=_safe_float(st.get("start_time")) or 0.0,
                    language=str(tags.get("language") or "").lower(),
                )
            )


def _populate_from_ffmpeg_stderr(info: MediaInspection, stderr: str, p: Path) -> None:
    m_dur = _DURATION_RE.search(stderr)
    if m_dur:
        h, m, s = m_dur.groups()
        info.duration_sec = int(h) * 3600 + int(m) * 60 + float(s)
    m_start = _START_TIME_RE.search(stderr)
    if m_start:
        info.container_start_time = float(m_start.group(1))
    m_inp = re.search(r"Input #\d+,\s*([a-zA-Z0-9_,]+),\s*from", stderr)
    info.format_name = (m_inp.group(1).lower() if m_inp else p.suffix.lstrip(".").lower())

    for line in stderr.splitlines():
        if "Stream #" in line and ": Video:" in line and info.video is None:
            after_vid = line.split(": Video:", 1)[1].strip()
            m_codec = re.match(r"([A-Za-z0-9_]+)", after_vid)
            codec = m_codec.group(1).lower() if m_codec else ""
            m_prof = re.match(r"[A-Za-z0-9_]+\s*\(([^)]+)\)", after_vid)
            profile = m_prof.group(1).strip() if m_prof else ""
            m_pix = re.search(r"\b(yuv[a-z0-9]+|nv12|nv21|rgb\d+|bgr\d+|gbrp\w*|gray\w*)\b", after_vid)
            pix_fmt = m_pix.group(1).lower() if m_pix else ""
            m_res = re.search(r"(?<![0-9xX])(\d{2,5})x(\d{2,5})\b", after_vid)
            w_val = int(m_res.group(1)) if m_res else 0
            h_val = int(m_res.group(2)) if m_res else 0
            m_fps = re.search(r"(\d+(?:\.\d+)?)\s*fps\b", after_vid) or re.search(r"(\d+(?:\.\d+)?)\s*tbr\b", after_vid)
            fps_val = float(m_fps.group(1)) if m_fps else 0.0
            info.video = VideoStreamInfo(
                codec_name=codec,
                profile=profile,
                width=w_val,
                height=h_val,
                pix_fmt=pix_fmt,
                avg_fps=fps_val,
                nominal_fps=fps_val,
                duration_sec=info.duration_sec,
                start_time=info.container_start_time,
            )

    for idx, m_aud in enumerate(_AUDIO_STREAM_RE.finditer(stderr)):
        lang, codec, sr_str, ch_desc = m_aud.groups()
        ch_low = (ch_desc or "").lower()
        channels = 1 if "mono" in ch_low else (2 if "stereo" in ch_low else 2)
        info.audio_streams.append(
            AudioStreamInfo(
                index=idx,
                codec_name=(codec or "").lower(),
                sample_rate=int(sr_str),
                channels=channels,
                duration_sec=info.duration_sec,
                start_time=info.container_start_time,
                language=(lang or "").lower(),
            )
        )


def _classify_media_inspection(
    info: MediaInspection,
    *,
    target_fps: float = 1.0,
    require_audio: bool = False,
) -> None:
    reasons: list[str] = []
    if info.video is None:
        if info.duration_sec is None and not info.audio_streams:
            info.classification = MediaClassification.CORRUPT
            reasons.append("sin_streams_ni_duracion")
        else:
            info.classification = MediaClassification.NO_VIDEO
            reasons.append("sin_pista_video")
        info.reasons = reasons
        return

    v = info.video
    eff_dur = info.duration_sec if (info.duration_sec is not None and info.duration_sec > 0) else v.duration_sec
    if eff_dur is None or eff_dur <= 0.1 or v.width <= 0 or v.height <= 0 or not v.codec_name:
        info.classification = MediaClassification.INCOMPLETE_METADATA
        reasons.append("metadatos_incompletos_duracion_o_dimensiones")
        info.reasons = reasons
        return

    if info.duration_sec is None:
        info.duration_sec = eff_dur

    # Validar anomalías temporales (PTS iniciales negativos fuertes, desfase A/V o divergencia de duración)
    if v.start_time < -0.5 or v.start_time > 2.0 or info.container_start_time < -0.5:
        info.classification = MediaClassification.ANOMALOUS_TIMESTAMPS
        reasons.append(f"start_time_video_anomalo:{v.start_time:.2f}s")
        info.reasons = reasons
        return

    if info.has_audio:
        a = info.audio_streams[0]
        if abs(a.start_time - v.start_time) > 0.5:
            info.classification = MediaClassification.ANOMALOUS_TIMESTAMPS
            reasons.append(f"desfase_inicio_av:{abs(a.start_time - v.start_time):.2f}s")
            info.reasons = reasons
            return
        if a.duration_sec is not None and v.duration_sec is not None and abs(a.duration_sec - v.duration_sec) > 2.5:
            info.classification = MediaClassification.ANOMALOUS_TIMESTAMPS
            reasons.append(f"duracion_av_divergente:{abs(a.duration_sec - v.duration_sec):.2f}s")
            info.reasons = reasons
            return
    elif require_audio:
        info.classification = MediaClassification.NO_AUDIO
        reasons.append("sin_pista_audio_requerida")
        info.reasons = reasons
        return

    # Evaluar criterios técnicos conservadores de proxy compatible (jamás por nombre de archivo)
    container_ok = any(tok in info.format_name for tok in ("mp4", "mov", "m4v", "3gp", "isom"))
    codec_ok = v.codec_name == "h264"
    pix_ok = (not v.pix_fmt) or (v.pix_fmt in ("yuv420p", "yuvj420p"))
    res_ok = v.height <= 480 and v.width <= 864
    max_allowed_fps = max(target_fps * 1.25, target_fps + 0.35)
    eff_fps = v.avg_fps if v.avg_fps > 0 else v.nominal_fps
    fps_ok = 0.2 <= eff_fps <= max_allowed_fps
    audio_ok = True
    if info.has_audio:
        a0 = info.audio_streams[0]
        if a0.codec_name not in ("aac", "mp3", "opus"):
            audio_ok = False
            reasons.append(f"codec_audio_no_proxy:{a0.codec_name}")
        elif a0.sample_rate > 0 and a0.sample_rate < 8000:
            audio_ok = False
            reasons.append(f"sample_rate_bajo:{a0.sample_rate}")

    if not container_ok:
        reasons.append(f"contenedor_no_mp4:{info.format_name}")
    if not codec_ok:
        reasons.append(f"codec_video_no_h264:{v.codec_name}")
    if not pix_ok:
        reasons.append(f"pix_fmt_no_yuv420p:{v.pix_fmt}")
    if not res_ok:
        reasons.append(f"resolucion_alta:{v.width}x{v.height}")
    if not fps_ok:
        reasons.append(f"fps_fuera_de_rango:{eff_fps:g}>{max_allowed_fps:g}")

    if container_ok and codec_ok and pix_ok and res_ok and fps_ok and audio_ok:
        info.classification = MediaClassification.COMPATIBLE_PROXY
        reasons.append("proxy_480p_h264_compatible")
    elif res_ok and (codec_ok or container_ok):
        info.classification = MediaClassification.PARTIALLY_COMPATIBLE_PROXY
    else:
        info.classification = MediaClassification.ORIGINAL_VIDEO

    info.reasons = reasons


def is_low_memory_mode() -> bool:
    return (os.getenv("SONORA_LOW_MEMORY") or "0").strip().lower() in {"1", "true", "yes"}


def get_ffmpeg_thread_args() -> list[str]:
    """En modo baja memoria (Render Free 512 MB) limita hilos de FFmpeg a 1 sin cambiar resolución ni calidad."""
    return ["-threads", "1"] if is_low_memory_mode() else []


def _video_output_limits() -> list[str]:
    """Input -threads applies only to decoding. Bound filtering and encoding too."""
    return ["-filter_threads", "1", "-threads:v", "1"] if is_low_memory_mode() else []


def get_ytdlp_js_runtime(prefer: str | None = None) -> tuple[str, list[str]]:
    """
    Selecciona el runtime JS para el solver EJS de yt-dlp y registra explícitamente cuál se usa.
    Prioridad en modo 'auto': quickjs (qjs, ~15 MB RAM) -> node -> deno.
    """
    mode = (prefer or os.getenv("SONORA_JS_RUNTIME") or "auto").strip().lower()
    qjs_bin = (os.getenv("QUICKJS_BIN") or "").strip() or shutil.which("qjs") or shutil.which("quickjs")
    node_bin = shutil.which("node")
    deno_bin = shutil.which("deno")

    if mode in ("auto", "quickjs") and qjs_bin and Path(qjs_bin).exists():
        print(f"[YT-JS] runtime=quickjs bin={qjs_bin}")
        return "quickjs", ["--js-runtimes", f"quickjs:{qjs_bin}", "--remote-components", "ejs:github"]

    if mode in ("auto", "node") and node_bin:
        print(f"[YT-JS] runtime=node bin={node_bin}")
        return "node", ["--js-runtimes", "node", "--remote-components", "ejs:github"]

    if mode in ("auto", "deno") and deno_bin:
        print(f"[YT-JS] runtime=deno bin={deno_bin}")
        return "deno", ["--js-runtimes", "deno", "--remote-components", "ejs:github"]

    print("[YT-JS] runtime=none (sin runtime JS disponible en PATH)")
    return "none", []


def get_ffmpeg_exe() -> str:
    """Devuelve la ruta de ffmpeg del sistema o el binario incluido en imageio-ffmpeg."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def get_media_duration(path: Path) -> float:
    """Obtiene la duración en segundos de un archivo multimedia usando `ffmpeg -i`."""
    ffmpeg = get_ffmpeg_exe()
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    match = _DURATION_RE.search(proc.stderr)
    if not match:
        raise RuntimeError(
            f"No se pudo determinar la duración de {path}. Salida de FFmpeg:\n{proc.stderr[-600:]}"
        )
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def has_audio_stream(path: Path) -> bool:
    """Comprueba si el archivo multimedia contiene al menos una pista de audio."""
    return get_audio_stream_count(path) > 0


def get_audio_stream_count(path: Path) -> int:
    """Cuenta cuántas pistas de audio tiene un archivo multimedia."""
    ffmpeg = get_ffmpeg_exe()
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return len(re.findall(r"Stream #\d+:\d+.*:\s*Audio:", proc.stderr))


def cut_clip(
    input_path: Path,
    output_path: Path,
    start_sec: float = 0.0,
    duration_sec: float | None = None,
) -> Path:
    """Recorta un fragmento con marcas de tiempo limpias desde 0.0s y tamaño compacto."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = get_ffmpeg_exe()

    cmd = [ffmpeg, "-y", *get_ffmpeg_thread_args(), "-ss", f"{max(0.0, start_sec):.3f}", "-i", str(input_path)]
    if duration_sec is not None and duration_sec > 0:
        cmd.extend(["-t", f"{duration_sec:.3f}"])

    cmd.extend(
        [
            "-c:v",
            "libx264",
            *_video_output_limits(),
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(output_path),
        ]
    )

    t_cut = time.monotonic()
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    cut_ms = round((time.monotonic() - t_cut) * 1000.0, 2)
    log_memory_snapshot(
        "cut_clip_done",
        extra={
            "exit_code": proc.returncode,
            "elapsed_ms": cut_ms,
            "threads": "1" if is_low_memory_mode() else "auto",
        },
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Error al recortar el video {input_path}:\n{proc.stderr[-1000:]}"
        )
    return output_path


def make_analysis_clip(
    input_path: Path,
    output_path: Path,
    start_sec: float = 0.0,
    duration_sec: float | None = None,
    fps: float = 1.0,
    *,
    allow_proxy_reuse: bool = True,
    require_audio: bool = False,
    diagnostics_out: list[MediaPrepDiagnostics] | None = None,
    platform_name: str | None = None,
) -> Path:
    """Prepara un clip ligero en 480p para análisis con Gemini.

    Optimización Fase 3.1 (conservadora):
    - Inspecciona el archivo real con ffprobe/ffmpeg antes de decidir ruta.
    - Reutiliza directamente un proxy compatible si cubre el archivo completo (0 recodificación).
    - Para sub-cortes desde t=0.0 de un proxy compatible, permite stream copy validando duración
      exacta post-corte (con respaldo automático a recodificación si hay desvío >1.5s).
    - En Linux nunca intenta `-hwaccel d3d11va` ni `C:/Windows/Fonts/arial.ttf`.
    - Conserva audio compatible sin recodificarlo cuando es seguro (`-c:a copy`), o recodifica a AAC 64k.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = get_ffmpeg_exe()
    if not ffmpeg or not Path(ffmpeg).exists():
        raise MediaProcessingError(MediaErrorCode.FFMPEG_MISSING, "FFmpeg no encontrado en el entorno.")

    fps_val = max(0.25, min(2.0, float(fps)))
    fps_str = f"{fps_val:g}"
    safe_start = max(0.0, float(start_sec))
    inspection = inspect_media_file(
        input_path,
        target_fps=fps_val,
        require_audio=require_audio,
        ffmpeg_bin=ffmpeg,
    )

    if inspection.classification == MediaClassification.CORRUPT:
        raise MediaProcessingError(
            MediaErrorCode.CORRUPT_FILE,
            f"El archivo multimedia '{input_path.name}' está corrupto o ilegible ({','.join(inspection.reasons)}).",
        )
    if inspection.classification == MediaClassification.NO_VIDEO:
        raise MediaProcessingError(
            MediaErrorCode.UNSUPPORTED_CODEC,
            f"El archivo '{input_path.name}' no contiene pista de video.",
        )
    if inspection.classification == MediaClassification.NO_AUDIO and require_audio:
        raise MediaProcessingError(
            MediaErrorCode.NO_AUDIO,
            f"El archivo '{input_path.name}' no contiene pista de audio requerida.",
        )

    total_dur = inspection.duration_sec or 0.0
    covers_full_file = (
        safe_start <= 0.05
        and (duration_sec is None or (total_dur > 0 and duration_sec >= total_dur - 0.5))
    )

    # Ruta rápida 1: reutilización directa sin recodificación ni copia para proxy compatible completo
    if allow_proxy_reuse and inspection.classification == MediaClassification.COMPATIBLE_PROXY and covers_full_file:
        diag = MediaPrepDiagnostics(
            input_name=input_path.name,
            classification=inspection.classification.value,
            route_chosen="direct_reuse",
            reason=",".join(inspection.reasons),
            ffprobe_ms=inspection.probe_ms,
            ffmpeg_ms=0.0,
            input_duration_sec=inspection.duration_sec,
            output_duration_sec=inspection.duration_sec,
            input_size_bytes=inspection.size_bytes,
            output_size_bytes=inspection.size_bytes,
            exit_code=0,
        )
        if diagnostics_out is not None:
            diagnostics_out.append(diag)
        print(
            f"[MEDIA:direct_reuse] file={input_path.name} dur={total_dur:.1f}s "
            f"size_mb={inspection.size_bytes / (1024 * 1024):.1f} probe_ms={inspection.probe_ms:.0f}"
        )
        log_memory_snapshot(
            "make_analysis_clip_done",
            extra={"route": "reused_proxy", "probe_ms": round(inspection.probe_ms, 1), "threads": "0"},
        )
        return input_path

    # Ruta rápida 2 (conservadora): stream copy SOLO si inicia en t=0 (keyframe garantizado) y proxy es compatible
    if (
        allow_proxy_reuse
        and inspection.classification == MediaClassification.COMPATIBLE_PROXY
        and safe_start <= 0.01
        and duration_sec is not None
        and duration_sec > 0
        and total_dur > 0
    ):
        t_copy = time.monotonic()
        copy_cmd = [
            ffmpeg,
            "-y",
            "-nostdin",
            *get_ffmpeg_thread_args(),
            "-i",
            str(input_path),
            "-t",
            f"{duration_sec:.3f}",
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(output_path),
        ]
        try:
            proc_copy = subprocess.run(
                copy_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(60, int(duration_sec * 0.5)),
            )
            copy_ms = round((time.monotonic() - t_copy) * 1000.0, 2)
            if proc_copy.returncode == 0 and output_path.exists() and output_path.stat().st_size > 1000:
                out_insp = inspect_media_file(output_path, target_fps=fps_val, ffmpeg_bin=ffmpeg)
                expected_dur = min(duration_sec, total_dur)
                out_dur = out_insp.duration_sec or 0.0
                if out_dur > 0 and abs(out_dur - expected_dur) <= 1.5:
                    diag = MediaPrepDiagnostics(
                        input_name=input_path.name,
                        classification=inspection.classification.value,
                        route_chosen="stream_copy_validated",
                        reason="proxy_compatible_corte_desde_keyframe_inicial",
                        ffprobe_ms=inspection.probe_ms,
                        ffmpeg_ms=copy_ms,
                        input_duration_sec=inspection.duration_sec,
                        output_duration_sec=out_dur,
                        input_size_bytes=inspection.size_bytes,
                        output_size_bytes=output_path.stat().st_size,
                        exit_code=0,
                    )
                    if diagnostics_out is not None:
                        diagnostics_out.append(diag)
                    print(
                        f"[MEDIA:stream_copy_validated] file={input_path.name} dur={out_dur:.1f}s "
                        f"ffmpeg_ms={copy_ms:.0f}"
                    )
                    log_memory_snapshot(
                        "make_analysis_clip_done",
                        extra={"route": "stream_copy_validated", "elapsed_ms": copy_ms, "threads": "1" if is_low_memory_mode() else "auto"},
                    )
                    return output_path
            output_path.unlink(missing_ok=True)
        except Exception:
            output_path.unlink(missing_ok=True)

    # Ruta segura de recodificación (adaptada al entorno real: sin d3d11va ni arial.ttf en Linux)
    clip_timeout = max(240, int((duration_sec or 480.0) * 0.8))
    attempts = build_analysis_attempts(fps_str, platform_name=platform_name, include_clock=True)

    # Si el audio ya es AAC compatible y los timestamps son sanos, conservar audio sin recodificar
    can_copy_audio = (
        inspection.has_audio
        and inspection.primary_audio is not None
        and inspection.primary_audio.codec_name == "aac"
        and inspection.classification != MediaClassification.ANOMALOUS_TIMESTAMPS
        and safe_start <= 0.01
    )
    audio_args = ["-c:a", "copy"] if can_copy_audio else ["-c:a", "aac", "-b:a", "64k"]

    for idx_att, (hw_args, attempt_vf, mode_label) in enumerate(attempts):
        is_last = idx_att == len(attempts) - 1
        t_ff = time.monotonic()
        cmd = [ffmpeg, "-y", "-nostdin", *get_ffmpeg_thread_args(), *hw_args, "-ss", f"{safe_start:.3f}", "-i", str(input_path)]
        if duration_sec is not None and duration_sec > 0:
            cmd.extend(["-t", f"{duration_sec:.3f}"])
        cmd.extend(
            [
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-vf",
                attempt_vf,
                "-c:v",
                "libx264",
                *_video_output_limits(),
                "-pix_fmt",
                "yuv420p",
                "-preset",
                "ultrafast",
                "-crf",
                "28",
                *audio_args,
                "-movflags",
                "+faststart",
                str(output_path),
            ]
        )
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=clip_timeout,
            )
            ff_ms = round((time.monotonic() - t_ff) * 1000.0, 2)
        except subprocess.TimeoutExpired as exc:
            output_path.unlink(missing_ok=True)
            if not is_last:
                print(f"[FFmpeg] Aviso: {mode_label} excedió {clip_timeout} s; probando respaldo...")
                continue
            raise MediaProcessingError(
                MediaErrorCode.TIMEOUT,
                f"FFmpeg excedió el tiempo límite ({clip_timeout} s) al generar {output_path.name}.",
            ) from exc
        except OSError as exc:
            output_path.unlink(missing_ok=True)
            if getattr(exc, "errno", None) == 28 or "no space left" in str(exc).lower():
                raise MediaProcessingError(
                    MediaErrorCode.INSUFFICIENT_SPACE,
                    f"Espacio insuficiente en disco al generar {output_path.name}.",
                ) from exc
            raise

        if proc.returncode == 0 and output_path.exists() and output_path.stat().st_size > 1000:
            out_insp = inspect_media_file(output_path, target_fps=fps_val, ffmpeg_bin=ffmpeg)
            diag = MediaPrepDiagnostics(
                input_name=input_path.name,
                classification=inspection.classification.value,
                route_chosen="safe_reencode_with_clock" if "drawtext=" in attempt_vf else "safe_reencode_cpu",
                reason=",".join(inspection.reasons) or "recodificacion_segura",
                ffprobe_ms=inspection.probe_ms,
                ffmpeg_ms=ff_ms,
                input_duration_sec=inspection.duration_sec,
                output_duration_sec=out_insp.duration_sec,
                input_size_bytes=inspection.size_bytes,
                output_size_bytes=output_path.stat().st_size,
                exit_code=0,
            )
            if diagnostics_out is not None:
                diagnostics_out.append(diag)
            log_memory_snapshot(
                "make_analysis_clip_done",
                extra={
                    "route": diag.route_chosen,
                    "elapsed_ms": ff_ms,
                    "threads": "1" if is_low_memory_mode() else "auto",
                },
            )
            return output_path

        output_path.unlink(missing_ok=True)
        err_low = (proc.stderr or "").lower()
        if "no space left" in err_low:
            raise MediaProcessingError(
                MediaErrorCode.INSUFFICIENT_SPACE,
                f"Espacio insuficiente en disco al generar {output_path.name}.",
                exit_code=proc.returncode,
            )
        if not is_last:
            continue
        raise MediaProcessingError(
            MediaErrorCode.REENCODE_FAILED,
            f"Error al generar clip de análisis {output_path.name}:\n{proc.stderr[-1000:]}",
            exit_code=proc.returncode,
        )

    return output_path


def download_from_url(url: str, output_dir: Path, timeout_sec: int = 180) -> Path:
    """Descarga un video ligero (<=480p) a MP4 usando yt-dlp + PO Token Provider (sin cookies)."""
    output_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg = get_ffmpeg_exe()

    before = set(output_dir.glob("*.mp4"))
    output_template = str(output_dir / "%(title).80s_%(id)s.%(ext)s")

    # Seleccionar runtime JS (priorizando QuickJS para bajo consumo de RAM, con Node como respaldo explícito)
    js_runtime, js_args = get_ytdlp_js_runtime()
    pot_args, pot_health = get_ytdlp_pot_args()

    # Solo necesitamos <=480p para análisis con Gemini (5x más rápido y evita errores de streams 4K/SABR)
    attempts: list[tuple[str, list[str]]] = [
        (
            f"estándar <=480p ({js_runtime}) + PO Token" if pot_args else f"estándar <=480p ({js_runtime}, sin PO Token)",
            [
                *js_args,
                *pot_args,
                "-f",
                "bv*[height<=480]+ba/b[height<=480]/bv*+ba/b",
                "--no-playlist",
                "--socket-timeout",
                "20",
                "--retries",
                "2",
                "--fragment-retries",
                "2",
            ],
        ),
        (
            f"cliente alterno web_safari/tv_embedded ({js_runtime})",
            [
                *js_args,
                *pot_args,
                "--extractor-args",
                "youtube:player_client=web_safari,tv_embedded",
                "-f",
                "bv*[height<=480]+ba/b[height<=480]/bv*+ba/b",
                "--no-playlist",
                "--socket-timeout",
                "20",
                "--retries",
                "1",
                "--fragment-retries",
                "1",
            ],
        ),
    ]
    # Respaldo explícito con Node.js si QuickJS falló (nunca silencioso; siempre queda registrado en [YT-DIAG])
    if js_runtime == "quickjs" and shutil.which("node"):
        attempts.append(
            (
                "respaldo explícito EJS con Node.js + PO Token",
                [
                    "--js-runtimes",
                    "node",
                    "--remote-components",
                    "ejs:github",
                    *pot_args,
                    "-f",
                    "bv*[height<=480]+ba/b[height<=480]/bv*+ba/b",
                    "--no-playlist",
                    "--socket-timeout",
                    "20",
                    "--retries",
                    "1",
                    "--fragment-retries",
                    "1",
                ],
            )
        )
    # Alternativa degradada sin PO Token solo si el proveedor estaba activo y falló durante la petición
    if pot_args:
        attempts.append(
            (
                f"respaldo degradado sin PO Token ({js_runtime})",
                [
                    *js_args,
                    "-f",
                    "bv*[height<=480]+ba/b[height<=480]/bv*+ba/b",
                    "--no-playlist",
                    "--socket-timeout",
                    "20",
                    "--retries",
                    "1",
                    "--fragment-retries",
                    "1",
                ],
            )
        )

    last_err = ""
    last_category = "unknown"
    last_friendly = "No se pudo descargar el enlace de YouTube."

    for idx, (label, extra_args) in enumerate(attempts):
        cmd = [
            sys.executable,
            "-m",
            "yt_dlp",
            "--ffmpeg-location",
            ffmpeg,
            *extra_args,
            "--merge-output-format",
            "mp4",
            "-o",
            output_template,
            url,
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
            )
        except subprocess.TimeoutExpired:
            last_category = "network_timeout"
            last_friendly = f"Se agotó el tiempo de espera ({timeout_sec}s) descargando el video."
            last_err = f"TimeoutExpired after {timeout_sec}s"
            log_ytdlp_diagnostic(f"download:{label}", last_category, last_err, pot_health)
            if idx < len(attempts) - 1:
                time.sleep(1.5)
            continue

        if proc.returncode == 0:
            if idx > 0:
                log_ytdlp_diagnostic(f"download:{label}", "recovered", "Descarga completada tras respaldo.", pot_health)
            break

        combined_err = (proc.stderr or proc.stdout or "").strip()
        err_lines = [ln for ln in combined_err.splitlines() if "ERROR:" in ln]
        last_err = err_lines[-1] if err_lines else combined_err[-240:]
        last_category, last_friendly, is_retryable = classify_ytdlp_error(combined_err)
        log_ytdlp_diagnostic(f"download:{label}", last_category, last_err, pot_health)

        # No reintentar videos restringidos ni bloqueos bot_check inequívocos (evita esperas y solicitudes inútiles)
        if not is_retryable:
            break
        if idx < len(attempts) - 1:
            time.sleep(1.5)
    else:
        raise RuntimeError(
            f"[yt-dlp:{last_category}] {last_friendly} ({last_err or 'código 1'})"
        )

    # Si salimos del loop con break por error no reintentable (video_restricted o bot_check)
    if last_category in ("video_restricted", "bot_check") and not (set(output_dir.glob("*.mp4")) - before):
        raise RuntimeError(f"[yt-dlp:{last_category}] {last_friendly} ({last_err})")

    after = set(output_dir.glob("*.mp4"))
    new_files = sorted(after - before, key=lambda p: p.stat().st_mtime, reverse=True)
    if new_files:
        return new_files[0]

    all_mp4 = sorted(after, key=lambda p: p.stat().st_mtime, reverse=True)
    if all_mp4:
        return all_mp4[0]

    raise FileNotFoundError(
        f"yt-dlp terminó correctamente, pero no se encontró un .mp4 en {output_dir}."
    )
