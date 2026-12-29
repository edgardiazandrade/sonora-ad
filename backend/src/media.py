"""Utilidades multimedia basadas en FFmpeg y yt-dlp (sin pydub/ffprobe)."""

from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import imageio_ffmpeg

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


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

    cmd = [ffmpeg, "-y", "-ss", f"{max(0.0, start_sec):.3f}", "-i", str(input_path)]
    if duration_sec is not None and duration_sec > 0:
        cmd.extend(["-t", f"{duration_sec:.3f}"])

    cmd.extend(
        [
            "-c:v",
            "libx264",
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

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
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
) -> Path:
    """Genera un clip ligero en 480p (1 fps o 0.5 fps) con reloj MM:SS visible en pantalla."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = get_ffmpeg_exe()
    fps_str = f"{max(0.25, min(2.0, fps)):g}"

    vf_with_clock = (
        f"fps={fps_str},scale=-2:480,"
        "drawtext=fontfile='C\\:/Windows/Fonts/arial.ttf':"
        "text='%{eif\\:floor(max(0,t)/60)\\:d\\:2}\\:%{eif\\:mod(floor(max(0,t)),60)\\:d\\:2}':"
        "box=1:boxcolor=black@0.75:fontcolor=white:fontsize=28:x=12:y=12"
    )
    vf_plain = f"fps={fps_str},scale=-2:480"

    clip_timeout = max(240, int((duration_sec or 480.0) * 0.8))
    # Probar primero decodificación por hardware Intel Arc (d3d11va) y respaldar en CPU si falla
    attempts = [
        (["-hwaccel", "d3d11va"], vf_with_clock, "Intel Arc (d3d11va) + reloj"),
        ([], vf_with_clock, "CPU + reloj"),
        ([], vf_plain, "CPU sin reloj"),
    ]
    for hw_args, attempt_vf, mode_label in attempts:
        cmd = [ffmpeg, "-y", "-nostdin", *hw_args, "-ss", f"{max(0.0, start_sec):.3f}", "-i", str(input_path)]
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
                "-pix_fmt",
                "yuv420p",
                "-preset",
                "ultrafast",
                "-crf",
                "28",
                "-c:a",
                "aac",
                "-b:a",
                "64k",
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
        except subprocess.TimeoutExpired:
            output_path.unlink(missing_ok=True)
            if attempt_vf != vf_plain:
                print(f"[FFmpeg] Aviso: {mode_label} excedió {clip_timeout} s; probando respaldo...")
                continue
            raise RuntimeError(f"FFmpeg excedió el tiempo límite ({clip_timeout} s) al generar {output_path}.")
        if proc.returncode == 0 and output_path.exists() and output_path.stat().st_size > 1000:
            return output_path
        output_path.unlink(missing_ok=True)
        if attempt_vf != vf_plain:
            continue
        raise RuntimeError(
            f"Error al generar clip de análisis {output_path}:\n{proc.stderr[-1000:]}"
        )

    return output_path


def get_ytdlp_cookie_args() -> list[str]:
    """Devuelve ['--cookies', path] si hay cookies de YouTube configuradas (Secret File o env var)."""
    for candidate in (Path("/etc/secrets/cookies.txt"), Path("cookies.txt")):
        if candidate.is_file() and candidate.stat().st_size > 20:
            return ["--cookies", str(candidate)]

    raw_b64 = (os.getenv("YOUTUBE_COOKIES_B64") or "").strip()
    raw_txt = (os.getenv("YOUTUBE_COOKIES_TXT") or "").strip()
    content = ""
    if raw_b64:
        try:
            content = base64.b64decode(raw_b64).decode("utf-8", errors="replace")
        except Exception:
            content = ""
    elif raw_txt:
        content = raw_txt.replace("\\n", "\n")

    if content and len(content) > 20:
        tmp_cookie = Path(tempfile.gettempdir()) / "sonora_yt_cookies.txt"
        tmp_cookie.write_text(content, encoding="utf-8")
        return ["--cookies", str(tmp_cookie)]
    return []


def download_from_url(url: str, output_dir: Path) -> Path:
    """Descarga un video ligero (<=480p) a MP4 usando yt-dlp con respaldo automático de cliente."""
    output_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg = get_ffmpeg_exe()

    before = set(output_dir.glob("*.mp4"))
    output_template = str(output_dir / "%(title).80s_%(id)s.%(ext)s")

    # Detectar runtime JS local (node/deno) requerido por yt-dlp 2026+ para resolver desafíos EJS de YouTube
    js_args: list[str] = []
    if shutil.which("node"):
        js_args = ["--js-runtimes", "node", "--remote-components", "ejs:github"]
    elif shutil.which("deno"):
        js_args = ["--js-runtimes", "deno", "--remote-components", "ejs:github"]

    cookie_args = get_ytdlp_cookie_args()

    # Solo necesitamos <=480p para análisis con Gemini (5x más rápido y evita errores de streams 4K/SABR)
    attempts = [
        (
            "estándar <=480p",
            [
                *js_args,
                *cookie_args,
                "-f",
                "bv*[height<=480]+ba/b[height<=480]/bv*+ba/b",
                "--no-playlist",
                "--retries",
                "3",
                "--fragment-retries",
                "3",
            ],
        ),
        (
            "cliente alterno tv/web_safari",
            [
                *js_args,
                *cookie_args,
                "--extractor-args",
                "youtube:player_client=tv_embedded,web_safari,ios",
                "-f",
                "bv*[height<=480]+ba/b[height<=480]/bv*+ba/b",
                "--no-playlist",
                "--retries",
                "2",
            ],
        ),
        (
            "respaldo automático",
            [
                *js_args,
                *cookie_args,
                "--no-playlist",
                "--retries",
                "3",
            ],
        ),
    ]

    last_err = ""
    for label, extra_args in attempts:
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
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode == 0:
            break
        combined_err = (proc.stderr or proc.stdout or "").strip()
        err_lines = [ln for ln in combined_err.splitlines() if "ERROR:" in ln]
        last_err = err_lines[-1] if err_lines else combined_err[-240:]
        print(f"[yt-dlp] Intento ({label}) falló: {last_err}")
    else:
        raise RuntimeError(
            f"yt-dlp no pudo descargar este enlace ({last_err or 'código 1'}). "
            "Verifica que el video sea público, sin restricción de edad ni DRM."
        )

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
