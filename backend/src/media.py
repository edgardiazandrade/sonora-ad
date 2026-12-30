"""Utilidades multimedia basadas en FFmpeg y yt-dlp (sin pydub/ffprobe)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import imageio_ffmpeg

from src.pot_provider import (
    classify_ytdlp_error,
    get_ytdlp_pot_args,
    log_ytdlp_diagnostic,
)

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


def is_low_memory_mode() -> bool:
    return (os.getenv("SONORA_LOW_MEMORY") or "0").strip().lower() in {"1", "true", "yes"}


def get_ffmpeg_thread_args() -> list[str]:
    """En modo baja memoria (Render Free 512 MB) limita hilos de FFmpeg a 1 sin cambiar resolución ni calidad."""
    return ["-threads", "1"] if is_low_memory_mode() else []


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
        cmd = [ffmpeg, "-y", "-nostdin", *get_ffmpeg_thread_args(), *hw_args, "-ss", f"{max(0.0, start_sec):.3f}", "-i", str(input_path)]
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
