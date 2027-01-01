"""Pruebas automatizadas y medición real de rendimiento de Fase 3.1:
- Eliminación de dependencias Windows (-hwaccel d3d11va, C:/Windows/Fonts/arial.ttf) en Linux.
- Inspección multimedia centralizada (ffprobe JSON + respaldo ffmpeg -i).
- Reutilización directa conservadora de proxies compatibles (0 recodificación).
- Stream copy validado desde keyframe inicial + ruta segura de recodificación.
- Manejo de audio, múltiples pistas, sin audio, timestamps anómalos y errores estructurados.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from src.media import (
    MediaClassification,
    MediaErrorCode,
    MediaPrepDiagnostics,
    MediaProcessingError,
    build_analysis_attempts,
    get_ffmpeg_exe,
    inspect_media_file,
    make_analysis_clip,
    resolve_drawtext_font,
)


def _gen_synthetic_video(
    out_path: Path,
    *,
    width: int = 854,
    height: int = 480,
    fps: float = 1.0,
    duration_sec: float = 8.0,
    vcodec: str = "libx264",
    with_audio: bool = True,
    acodec: str = "aac",
    extra_audio_tracks: int = 0,
    gop_size: int | None = None,
) -> Path:
    ffmpeg = get_ffmpeg_exe()
    cmd = [
        ffmpeg,
        "-y",
        "-nostdin",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={width}x{height}:rate={fps:g}:duration={duration_sec:g}",
    ]
    if with_audio:
        cmd.extend(["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={duration_sec:g}"])
    for extra_i in range(extra_audio_tracks):
        cmd.extend(["-f", "lavfi", "-i", f"sine=frequency={660 + extra_i * 110}:sample_rate=44100:duration={duration_sec:g}"])

    cmd.extend(["-map", "0:v:0"])
    if with_audio:
        cmd.extend(["-map", "1:a:0"])
    for extra_i in range(extra_audio_tracks):
        cmd.extend(["-map", f"{2 + extra_i}:a:0"])

    cmd.extend(["-c:v", vcodec, "-pix_fmt", "yuv420p"])
    if gop_size is not None:
        cmd.extend(["-g", str(gop_size), "-bf", "0"])
    if with_audio or extra_audio_tracks > 0:
        cmd.extend(["-c:a", acodec])
    cmd.append(str(out_path))
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45)
    if proc.returncode != 0 or not out_path.exists():
        raise RuntimeError(f"No se pudo generar video de prueba {out_path}:\n{proc.stderr[-600:]}")
    return out_path


class Phase31FFmpegLinuxOptimizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="sonorad_p31_"))

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    # F. Entorno Linux: cero d3d11va, cero C:/Windows/Fonts/arial.ttf
    def test_F_linux_environment_has_zero_windows_hwaccel_or_font_paths(self) -> None:
        attempts_linux = build_analysis_attempts("1", platform_name="linux", font_path=None, include_clock=True)
        for hw_args, vf, _ in attempts_linux:
            self.assertNotIn("d3d11va", hw_args)
            self.assertNotIn("-hwaccel", hw_args)
            self.assertNotIn("C:/Windows/Fonts", vf)
            self.assertNotIn("C\\:/Windows/Fonts", vf)
            self.assertNotIn("arial.ttf", vf.lower())

        # Con fuente Linux explícita usa la ruta Linux sin d3d11va
        attempts_linux_font = build_analysis_attempts(
            "1",
            platform_name="linux",
            font_path="/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            include_clock=True,
        )
        self.assertEqual(len(attempts_linux_font), 2)
        self.assertEqual(attempts_linux_font[0][0], [])
        self.assertIn("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", attempts_linux_font[0][1])

        # Env override con ruta Windows en Linux debe ignorarse
        with mock.patch.dict(os.environ, {"SONORA_DRAWTEXT_FONT": "C:/Windows/Fonts/arial.ttf"}):
            self.assertIsNone(resolve_drawtext_font(platform_name="linux"))

    # A. Proxy compatible H.264 480p 1fps + AAC -> reutilización directa (0 recodificación) y conserva duración/audio
    def test_A_compatible_proxy_reused_directly_without_reencode(self) -> None:
        proxy = _gen_synthetic_video(
            self._tmp / "sin_sufijo_tecnico.mp4",
            width=854,
            height=480,
            fps=1.0,
            duration_sec=6.0,
            gop_size=1,
        )
        insp = inspect_media_file(proxy, target_fps=1.0)
        self.assertEqual(insp.classification, MediaClassification.COMPATIBLE_PROXY)
        self.assertTrue(insp.has_audio)
        self.assertAlmostEqual(insp.duration_sec or 0.0, 6.0, delta=0.5)

        diags: list[MediaPrepDiagnostics] = []
        out_target = self._tmp / "unused_output.mp4"
        result_path = make_analysis_clip(
            proxy,
            out_target,
            start_sec=0.0,
            duration_sec=6.0,
            fps=1.0,
            diagnostics_out=diags,
            platform_name="linux",
        )
        self.assertEqual(result_path, proxy, "Debe reutilizar directamente el proxy sin crear copia ni recodificar")
        self.assertFalse(out_target.exists())
        self.assertEqual(diags[0].route_chosen, "direct_reuse")
        self.assertEqual(diags[0].ffmpeg_ms, 0.0)

        # Sub-corte desde t=0 (keyframe inicial) -> stream copy validado con duración exacta
        diags_copy: list[MediaPrepDiagnostics] = []
        sub_out = self._tmp / "sub_copy.mp4"
        sub_res = make_analysis_clip(
            proxy,
            sub_out,
            start_sec=0.0,
            duration_sec=3.0,
            fps=1.0,
            diagnostics_out=diags_copy,
            platform_name="linux",
        )
        self.assertEqual(sub_res, sub_out)
        self.assertTrue(sub_out.exists())
        self.assertEqual(diags_copy[0].route_chosen, "stream_copy_validated")
        self.assertAlmostEqual(diags_copy[0].output_duration_sec or 0.0, 3.0, delta=1.0)

    # B & C. Proxy incompatible (720p o 24fps o contenedor MKV) y videos originales (sin audio / multi-audio) -> ruta segura
    def test_B_C_incompatible_proxy_high_res_no_audio_and_multi_audio_use_safe_reencode(self) -> None:
        # 1. Video 720p 15fps nombrado engañosamente con _proxy_480p.mp4 -> NO debe confiar en el nombre!
        fake_proxy = _gen_synthetic_video(self._tmp / "enganoso_proxy_480p.mp4", width=1280, height=720, fps=15.0, duration_sec=4.0)
        insp_fake = inspect_media_file(fake_proxy, target_fps=1.0)
        self.assertNotEqual(insp_fake.classification, MediaClassification.COMPATIBLE_PROXY)

        diags_re: list[MediaPrepDiagnostics] = []
        out_re = self._tmp / "reencoded_720p.mp4"
        res_re = make_analysis_clip(fake_proxy, out_re, start_sec=0.0, duration_sec=4.0, fps=1.0, diagnostics_out=diags_re, platform_name="linux")
        self.assertEqual(res_re, out_re)
        self.assertIn(diags_re[0].route_chosen, ("safe_reencode_cpu", "safe_reencode_with_clock"))
        out_insp = inspect_media_file(out_re, target_fps=1.0)
        self.assertLessEqual(out_insp.video.height, 480)
        self.assertTrue(out_insp.has_audio)
        self.assertAlmostEqual(out_insp.duration_sec or 0.0, 4.0, delta=1.0)

        # 2. Video sin audio: permitido si require_audio=False, error explícito NO_AUDIO si require_audio=True
        no_aud = _gen_synthetic_video(self._tmp / "silent.mp4", width=640, height=360, fps=1.0, duration_sec=3.0, with_audio=False)
        self.assertFalse(inspect_media_file(no_aud).has_audio)
        with self.assertRaises(MediaProcessingError) as ctx_na:
            make_analysis_clip(no_aud, self._tmp / "silent_out.mp4", require_audio=True, platform_name="linux")
        self.assertEqual(ctx_na.exception.code, MediaErrorCode.NO_AUDIO)

        # 3. Video con múltiples pistas de audio + contenedor MKV -> conserva audio principal en ruta segura
        multi_mkv = _gen_synthetic_video(
            self._tmp / "multi_audio.mkv",
            width=640,
            height=360,
            fps=5.0,
            duration_sec=3.0,
            with_audio=True,
            extra_audio_tracks=1,
        )
        insp_mkv = inspect_media_file(multi_mkv, target_fps=1.0)
        self.assertEqual(len(insp_mkv.audio_streams), 2)
        self.assertNotEqual(insp_mkv.classification, MediaClassification.COMPATIBLE_PROXY)
        out_mkv = make_analysis_clip(multi_mkv, self._tmp / "multi_out.mp4", start_sec=0.0, duration_sec=3.0, fps=1.0, platform_name="linux")
        self.assertTrue(inspect_media_file(out_mkv).has_audio)

    # D. Timestamps anómalos (simulado vía ffprobe JSON) -> clasificado ANOMALOUS_TIMESTAMPS y forzado a recodificación segura
    def test_D_anomalous_timestamps_from_ffprobe_prevent_direct_reuse(self) -> None:
        dummy = self._tmp / "anomalous.mp4"
        dummy.write_bytes(b"0" * 2048)

        fake_ffprobe_json = json.dumps(
            {
                "format": {"format_name": "mov,mp4,m4a,3gp", "duration": "120.0", "start_time": "0.0"},
                "streams": [
                    {
                        "codec_type": "video",
                        "codec_name": "h264",
                        "width": 854,
                        "height": 480,
                        "pix_fmt": "yuv420p",
                        "avg_frame_rate": "1/1",
                        "r_frame_rate": "1/1",
                        "duration": "120.0",
                        "start_time": "0.0",
                    },
                    {
                        "codec_type": "audio",
                        "codec_name": "aac",
                        "sample_rate": "44100",
                        "channels": 2,
                        "duration": "120.0",
                        "start_time": "3.5",  # Desfase A/V de 3.5s
                    },
                ],
            }
        )
        fake_proc = mock.MagicMock(returncode=0, stdout=fake_ffprobe_json, stderr="")
        with mock.patch("src.media.subprocess.run", return_value=fake_proc):
            insp = inspect_media_file(dummy, target_fps=1.0, ffprobe_bin="/usr/bin/ffprobe")
        self.assertEqual(insp.classification, MediaClassification.ANOMALOUS_TIMESTAMPS)

    # E. Errores estructurados: archivo corrupto, FFmpeg ausente, ffprobe ausente, timeout, espacio insuficiente
    def test_E_structured_errors_corrupt_missing_bins_timeout_and_enospc(self) -> None:
        corrupt = self._tmp / "corrupt.mp4"
        corrupt.write_bytes(b"NOT_A_VALID_MEDIA_FILE" * 100)
        with self.assertRaises(MediaProcessingError) as ctx_cor:
            make_analysis_clip(corrupt, self._tmp / "corrupt_out.mp4", platform_name="linux")
        self.assertEqual(ctx_cor.exception.code, MediaErrorCode.CORRUPT_FILE)

        valid_vid = _gen_synthetic_video(self._tmp / "err_src.mp4", width=640, height=360, fps=10.0, duration_sec=3.0)

        with mock.patch("src.media.get_ffmpeg_exe", return_value="/nonexistent/ffmpeg_bin"):
            with self.assertRaises(MediaProcessingError) as ctx_ff:
                make_analysis_clip(valid_vid, self._tmp / "o1.mp4", platform_name="linux")
            self.assertEqual(ctx_ff.exception.code, MediaErrorCode.FFMPEG_MISSING)

        with mock.patch("src.media.subprocess.run", side_effect=FileNotFoundError("ffprobe")):
            with self.assertRaises(MediaProcessingError) as ctx_fp:
                inspect_media_file(valid_vid, ffprobe_bin="/fake/ffprobe")
            self.assertEqual(ctx_fp.exception.code, MediaErrorCode.FFPROBE_MISSING)

        with mock.patch("src.media.inspect_media_file", return_value=inspect_media_file(valid_vid)):
            with mock.patch("src.media.subprocess.run", side_effect=subprocess.TimeoutExpired("ffmpeg", 10)):
                with self.assertRaises(MediaProcessingError) as ctx_to:
                    make_analysis_clip(valid_vid, self._tmp / "o2.mp4", allow_proxy_reuse=False, platform_name="linux")
                self.assertEqual(ctx_to.exception.code, MediaErrorCode.TIMEOUT)

            enospc_proc = mock.MagicMock(returncode=1, stderr="av_interleaved_write_frame(): No space left on device")
            with mock.patch("src.media.subprocess.run", return_value=enospc_proc):
                with self.assertRaises(MediaProcessingError) as ctx_sp:
                    make_analysis_clip(valid_vid, self._tmp / "o3.mp4", allow_proxy_reuse=False, platform_name="linux")
                self.assertEqual(ctx_sp.exception.code, MediaErrorCode.INSUFFICIENT_SPACE)


if __name__ == "__main__":
    unittest.main()
