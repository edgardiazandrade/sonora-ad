"""Mezcla de audio con ducking automático y empaquetado MKV multipista accesible."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from src.media import get_audio_stream_count, get_ffmpeg_exe, has_audio_stream


def _generate_silence_wav(duration_sec: float, output_wav: Path) -> Path:
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = get_ffmpeg_exe()
    cmd = [
        ffmpeg,
        "-y",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=48000:cl=stereo",
        "-t",
        f"{max(0.1, duration_sec):.3f}",
        "-c:a",
        "pcm_s16le",
        str(output_wav),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"No se pudo generar silencio base:\n{proc.stderr[-600:]}")
    return output_wav


def _mix_clip_batch(
    clips: list[dict[str, Any]],
    total_duration: float,
    output_wav: Path,
) -> Path:
    """Mezcla un lote pequeño de clips con `adelay` sobre una pista estéreo de 48 kHz."""
    ffmpeg = get_ffmpeg_exe()
    script_path = output_wav.with_suffix(".filter.txt")

    cmd = [
        ffmpeg,
        "-y",
        "-f",
        "lavfi",
        "-t",
        f"{max(0.1, total_duration):.3f}",
        "-i",
        "anullsrc=r=48000:cl=stereo",
    ]
    filter_lines: list[str] = ["[0:a]aformat=sample_rates=48000:channel_layouts=stereo[base]"]
    mix_inputs = ["[base]"]

    for i, clip in enumerate(clips, start=1):
        cmd.extend(["-i", str(clip["wav_path"])])
        delay_ms = max(0, int(round(float(clip["start_sec"]) * 1000)))
        filter_lines.append(
            f"[{i}:a]aformat=sample_rates=48000:channel_layouts=stereo,"
            f"adelay={delay_ms}|{delay_ms}[c{i}]"
        )
        mix_inputs.append(f"[c{i}]")

    total_inputs = len(mix_inputs)
    filter_lines.append(
        f"{''.join(mix_inputs)}amix=inputs={total_inputs}:duration=first:"
        f"dropout_transition=0:normalize=0[out]"
    )
    script_path.write_text(";\n".join(filter_lines), encoding="utf-8")

    cmd.extend(
        [
            "-/filter_complex",
            str(script_path),
            "-map",
            "[out]",
            "-t",
            f"{max(0.1, total_duration):.3f}",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(output_wav),
        ]
    )

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0:
            raise RuntimeError(
                f"Error al construir la pista de voces {output_wav}:\n{proc.stderr[-1000:]}"
            )
    finally:
        script_path.unlink(missing_ok=True)
    return output_wav


def build_voice_track(
    clips: list[dict[str, Any]],
    total_duration: float,
    output_wav: Path,
    batch_size: int = 40,
) -> Path:
    """Coloca cada clip en su timestamp exacto en lotes para evitar el límite de línea de comandos de Windows."""
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    if not clips:
        return _generate_silence_wav(total_duration, output_wav)

    if len(clips) <= batch_size:
        return _mix_clip_batch(clips, total_duration, output_wav)

    batch_wavs: list[Path] = []
    temp_files: list[Path] = []
    try:
        for batch_idx, start_i in enumerate(range(0, len(clips), batch_size), start=1):
            batch = clips[start_i : start_i + batch_size]
            batch_wav = output_wav.with_name(f"{output_wav.stem}_batch_{batch_idx:02d}.wav")
            temp_files.append(batch_wav)
            temp_files.append(batch_wav.with_suffix(".filter.txt"))
            print(f"[Mixer] Combinando lote {batch_idx} ({len(batch)} clips)...")
            _mix_clip_batch(batch, total_duration, batch_wav)
            batch_wavs.append(batch_wav)

        batch_clips = [{"wav_path": bw, "start_sec": 0.0} for bw in batch_wavs]
        return build_voice_track(batch_clips, total_duration, output_wav, batch_size=batch_size)
    finally:
        for tf in temp_files:
            tf.unlink(missing_ok=True)


def mix_with_ducking(
    base_video: Path,
    voice_wav: Path,
    output_wav: Path,
    bg_volume: float = 0.80,
) -> Path:
    """Mezcla el audio base (atenuado solo con sidechain ducking cuando hay voz) y normaliza a -16 LUFS."""
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = get_ffmpeg_exe()

    if not has_audio_stream(base_video):
        filter_complex = (
            "[0:a]aformat=sample_rates=48000:channel_layouts=stereo,"
            "loudnorm=I=-16:TP=-1.5:LRA=11[out]"
        )
        cmd = [
            ffmpeg,
            "-y",
            "-i",
            str(voice_wav),
            "-filter_complex",
            filter_complex,
            "-map",
            "[out]",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(output_wav),
        ]
    else:
        vol_filter = f",volume={bg_volume:.2f}" if abs(bg_volume - 1.0) > 0.01 else ""
        filter_complex = (
            f"[0:a:0]aformat=sample_rates=48000:channel_layouts=stereo{vol_filter}[bg];"
            "[1:a]aformat=sample_rates=48000:channel_layouts=stereo,asplit=2[sc][vox];"
            "[bg][sc]sidechaincompress=threshold=0.015:ratio=12:attack=40:release=250[ducked];"
            "[ducked][vox]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            "loudnorm=I=-16:TP=-1.5:LRA=11[out]"
        )
        cmd = [
            ffmpeg,
            "-y",
            "-i",
            str(base_video),
            "-i",
            str(voice_wav),
            "-filter_complex",
            filter_complex,
            "-map",
            "[out]",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(output_wav),
        ]

    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(
            f"Error en mezcla con ducking {output_wav}:\n{proc.stderr[-1000:]}"
        )
    return output_wav


def _fmt_srt_time(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(ms_total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def write_spanish_srt(segments: list[Any], srt_path: Path) -> Path | None:
    """Genera un archivo .srt UTF-8 con los diálogos en español (0 tokens extra)."""
    entries: list[str] = []
    idx = 1
    for seg in segments:
        seg_type = getattr(seg, "type", None) or (seg.get("type") if isinstance(seg, dict) else None)
        if seg_type != "dialogue":
            continue
        text = (getattr(seg, "text", None) or (seg.get("text") if isinstance(seg, dict) else "") or "").strip()
        if not text or text == "...":
            continue
        start_s = float(getattr(seg, "start_sec", None) if hasattr(seg, "start_sec") else seg.get("start_sec", 0.0))
        end_s = float(getattr(seg, "end_sec", None) if hasattr(seg, "end_sec") else seg.get("end_sec", start_s + 1.5))
        if end_s <= start_s:
            end_s = start_s + 1.2
        entries.append(f"{idx}\n{_fmt_srt_time(start_s)} --> {_fmt_srt_time(end_s)}\n{text}\n")
        idx += 1

    if not entries:
        return None
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    srt_path.write_text("\n".join(entries), encoding="utf-8")
    return srt_path


def mux_accessible_video(
    video_path: Path,
    dub_wav: Path,
    dub_ad_wav: Path,
    output_path: Path,
    srt_path: Path | None = None,
    orig_lang: str = "jpn",
    orig_title: str = "Japonés (Original)",
) -> Path:
    """Empaqueta el video en MKV con 3 pistas de audio accesibles y subtítulos SRT opcionales."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = get_ffmpeg_exe()
    orig_has_audio = has_audio_stream(video_path)
    has_srt = srt_path is not None and srt_path.exists() and srt_path.stat().st_size > 10

    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(video_path),
        "-i",
        str(dub_ad_wav),
        "-i",
        str(dub_wav),
    ]
    if has_srt:
        cmd.extend(["-i", str(srt_path)])

    cmd.extend(
        [
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-map",
            "2:a:0",
        ]
    )
    if orig_has_audio:
        cmd.extend(["-map", "0:a:0"])
    if has_srt:
        cmd.extend(["-map", "3:s:0"])

    cmd.extend(
        [
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            # Pista 1: Doblaje + Audiodescripción (PCD visual, predeterminada en Proyectos AD)
            "-metadata:s:a:0",
            "language=spa",
            "-metadata:s:a:0",
            "title=Español (Doblaje + Audiodescripción)",
            "-disposition:a:0",
            "default+visual_impaired",
            # Pista 2: Solo doblaje al español
            "-metadata:s:a:1",
            "language=spa",
            "-metadata:s:a:1",
            "title=Español (Doblaje)",
            "-disposition:a:1",
            "0",
        ]
    )

    if orig_has_audio:
        # Pista 3: Audio original
        cmd.extend(
            [
                "-metadata:s:a:2",
                f"language={orig_lang}",
                "-metadata:s:a:2",
                f"title={orig_title}",
                "-disposition:a:2",
                "0",
            ]
        )

    if has_srt:
        cmd.extend(
            [
                "-c:s",
                "srt",
                "-metadata:s:s:0",
                "language=spa",
                "-metadata:s:s:0",
                "title=Español (Subtítulos)",
                "-disposition:s:0",
                "0",
            ]
        )

    cmd.append(str(output_path))

    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(
            f"Error al empaquetar MKV accesible {output_path}:\n{proc.stderr[-1000:]}"
        )
    return output_path


def mux_dub_only_video(
    video_path: Path,
    dub_wav: Path,
    output_path: Path,
    srt_path: Path | None = None,
    orig_lang: str = "jpn",
    orig_title: str = "Japonés (Original)",
) -> Path:
    """Empaqueta el video en MKV con doblaje en español (predeterminado), audio original y SRT opcional."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = get_ffmpeg_exe()
    orig_has_audio = has_audio_stream(video_path)
    has_srt = srt_path is not None and srt_path.exists() and srt_path.stat().st_size > 10

    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(video_path),
        "-i",
        str(dub_wav),
    ]
    if has_srt:
        cmd.extend(["-i", str(srt_path)])

    cmd.extend(["-map", "0:v:0", "-map", "1:a:0"])
    if orig_has_audio:
        cmd.extend(["-map", "0:a:0"])
    if has_srt:
        cmd.extend(["-map", "2:s:0"])

    cmd.extend(
        [
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-metadata:s:a:0",
            "language=spa",
            "-metadata:s:a:0",
            "title=Español (Doblaje)",
            "-disposition:a:0",
            "default",
        ]
    )
    if orig_has_audio:
        cmd.extend(
            [
                "-metadata:s:a:1",
                f"language={orig_lang}",
                "-metadata:s:a:1",
                f"title={orig_title}",
                "-disposition:a:1",
                "0",
            ]
        )
    if has_srt:
        cmd.extend(
            [
                "-c:s",
                "srt",
                "-metadata:s:s:0",
                "language=spa",
                "-metadata:s:s:0",
                "title=Español (Subtítulos)",
                "-disposition:s:0",
                "0",
            ]
        )

    cmd.append(str(output_path))
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(
            f"Error al empaquetar MKV de doblaje {output_path}:\n{proc.stderr[-1000:]}"
        )
    return output_path


def mux_ad_video(
    video_path: Path,
    ad_mixed_wav: Path,
    output_path: Path,
) -> Path:
    """Empaqueta el video con la pista AD como predeterminada y conserva las pistas previas."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = get_ffmpeg_exe()
    audio_count = get_audio_stream_count(video_path)

    def _build_cmd(copy_original_audio: bool) -> list[str]:
        cmd = [
            ffmpeg,
            "-y",
            "-i",
            str(video_path),
            "-i",
            str(ad_mixed_wav),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
        ]
        if audio_count >= 1:
            cmd.extend(["-map", "0:a:0"])
        if audio_count >= 2:
            cmd.extend(["-map", "0:a:1"])

        cmd.extend(["-c:v", "copy"])
        if copy_original_audio:
            cmd.extend(["-c:a:0", "aac", "-b:a:0", "192k"])
            if audio_count >= 1:
                cmd.extend(["-c:a:1", "copy"])
            if audio_count >= 2:
                cmd.extend(["-c:a:2", "copy"])
        else:
            cmd.extend(["-c:a", "aac", "-b:a", "192k"])

        cmd.extend(
            [
                "-metadata:s:a:0",
                "language=spa",
                "-metadata:s:a:0",
                "title=Español (Doblaje + Audiodescripción)",
                "-disposition:a:0",
                "default+visual_impaired",
            ]
        )
        if audio_count >= 1:
            cmd.extend(
                [
                    "-metadata:s:a:1",
                    "language=spa",
                    "-metadata:s:a:1",
                    "title=Español (Doblaje)",
                    "-disposition:a:1",
                    "0",
                ]
            )
        if audio_count >= 2:
            cmd.extend(
                [
                    "-metadata:s:a:2",
                    "language=jpn",
                    "-metadata:s:a:2",
                    "title=Japonés (Original)",
                    "-disposition:a:2",
                    "0",
                ]
            )
        cmd.append(str(output_path))
        return cmd

    proc = subprocess.run(
        _build_cmd(copy_original_audio=True),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode == 0:
        return output_path

    # Respaldo: recodificar pistas de audio a AAC si algún contenedor no permite stream copy
    proc2 = subprocess.run(
        _build_cmd(copy_original_audio=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc2.returncode != 0:
        raise RuntimeError(
            f"Error al empaquetar MKV con AD {output_path}:\n{proc2.stderr[-1000:]}"
        )
    return output_path
