from __future__ import annotations

import ast
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from src import youtube_adapter as ya
from src.analyzer import EpisodeScript, Segment
from src.overlay_exporter import export_overlay_package


def _make_fake_response(
    segments: list[dict],
    summary: str = "Resumen de prueba.",
    characters: list[str] | None = None,
    audio_is_spanish: bool = False,
    prompt_tokens: int = 12000,
    output_tokens: int = 800,
) -> SimpleNamespace:
    payload = {
        "summary_es_mx": summary,
        "audio_is_spanish": audio_is_spanish,
        "characters_identified": characters or ["Narrador"],
        "segments": segments,
    }
    return SimpleNamespace(
        text=json.dumps(payload, ensure_ascii=False),
        usage_metadata=SimpleNamespace(
            prompt_token_count=prompt_tokens,
            candidates_token_count=output_tokens,
            total_token_count=prompt_tokens + output_tokens,
        ),
    )


class YouTubeAdapterUnitTests(unittest.TestCase):
    # 1. URL válida de YouTube
    def test_01_valid_youtube_urls(self) -> None:
        for url, expected_id in [
            ("https://www.youtube.com/watch?v=UXqq0ZvbOnk", "UXqq0ZvbOnk"),
            ("https://youtu.be/UvvW8r12CeY?t=10", "UvvW8r12CeY"),
            ("https://www.youtube.com/shorts/dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ]:
            vid, canonical = ya.validate_youtube_url(url)
            self.assertEqual(vid, expected_id)
            self.assertEqual(canonical, f"https://www.youtube.com/watch?v={expected_id}")

    # 2. URL inválida
    def test_02_invalid_youtube_urls(self) -> None:
        for bad in ["", "not-a-url", "https://example.com/watch?v=12345678901", "ftp://youtube.com/watch?v=UXqq0ZvbOnk"]:
            with self.assertRaises(ya.YouTubeAdapterError) as ctx:
                ya.validate_youtube_url(bad)
            self.assertEqual(ctx.exception.category, "invalid_url")

    # 3. Extracción de video_id
    def test_03_extract_video_id(self) -> None:
        vid, _ = ya.validate_youtube_url("https://m.youtube.com/watch?v=jcG7KS7sPwl&feature=share")
        self.assertEqual(vid, "jcG7KS7sPwl")

    # 4. Envío directo a Gemini (Part + FileData + VideoMetadata fps=0.5, start_offset, end_offset)
    @patch("src.youtube_adapter.record_gemini_usage")
    @patch("src.youtube_adapter.check_gemini_quota_before_call")
    def test_04_direct_gemini_part_and_video_metadata(self, mock_check: MagicMock, mock_record: MagicMock) -> None:
        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = _make_fake_response(
            segments=[
                {
                    "start_time": "00:05.0",
                    "end_time": "00:10.0",
                    "type": "ad",
                    "speaker_id": "AD",
                    "character_name": "Narrador",
                    "voice_profile": "narrator_ad",
                    "emotion": "neutral",
                    "is_thought": False,
                    "is_silent_gap": True,
                    "text": "Un personaje camina por la calle iluminada.",
                }
            ]
        )

        script, info, model_used = ya.analyze_youtube_direct_url(
            "https://www.youtube.com/watch?v=UXqq0ZvbOnk",
            mode="ad",
            duration_override_sec=120.0,
            title_override="Video Demo",
            client_override=fake_client,
        )
        self.assertEqual(info.video_id, "UXqq0ZvbOnk")
        self.assertEqual(len(script.segments), 1)
        self.assertEqual(model_used, "gemini-3.5-flash-lite")

        call_kwargs = fake_client.models.generate_content.call_args.kwargs
        contents = call_kwargs["contents"]
        video_part = contents[0]
        self.assertEqual(video_part.file_data.file_uri, "https://www.youtube.com/watch?v=UXqq0ZvbOnk")
        self.assertAlmostEqual(video_part.video_metadata.fps, 0.5)
        self.assertEqual(video_part.video_metadata.start_offset, "0s")
        self.assertEqual(video_part.video_metadata.end_offset, "120s")
        mock_check.assert_called_once()
        mock_record.assert_called_once()

    # 5. Confirmar que el adaptador no importa yt_dlp
    def test_05_adapter_does_not_import_yt_dlp(self) -> None:
        source_path = BACKEND_ROOT / "src" / "youtube_adapter.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        imported_modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module.split(".")[0])
        self.assertNotIn("yt_dlp", imported_modules)
        self.assertNotIn("media", imported_modules)

    # 6. Confirmar que la ruta YouTube en main.py no llama a download_from_url
    def test_06_main_youtube_route_skips_download_from_url(self) -> None:
        import main as backend_main

        fake_script = EpisodeScript(
            summary="Resumen directo.",
            segments=[
                Segment(
                    type="ad",
                    start_sec=4.0,
                    end_sec=8.0,
                    speaker_id="AD",
                    character_name="Narrador",
                    voice_profile="narrator_ad",
                    emotion="neutral",
                    is_thought=False,
                    text="Plano general de la ciudad al amanecer.",
                )
            ],
        )
        fake_info = ya.YouTubeVideoInfo(
            video_id="UXqq0ZvbOnk",
            canonical_url="https://www.youtube.com/watch?v=UXqq0ZvbOnk",
            title="Video Publico",
            duration_sec=120.0,
            duration_source="override",
        )

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            overlay_dir = Path(tmp) / "pkg"
            argv = [
                "main.py",
                "--input",
                "https://www.youtube.com/watch?v=UXqq0ZvbOnk",
                "--mode",
                "ad",
                "--export-overlay",
                "--tts-provider",
                "device",
                "--output-dir",
                str(out_dir),
                "--output-file",
                str(overlay_dir),
            ]
            with patch.object(sys, "argv", argv), \
                 patch.object(backend_main, "analyze_youtube_direct_url", return_value=(fake_script, fake_info, "gemini-3.5-flash-lite")) as mock_direct, \
                 patch.object(backend_main, "download_from_url", side_effect=AssertionError("download_from_url NO debe llamarse")) as mock_dl:
                rc = backend_main.main()
                self.assertEqual(rc, 0)
                mock_direct.assert_called_once()
                mock_dl.assert_not_called()
                manifest_path = overlay_dir / "manifest.json"
                self.assertTrue(manifest_path.exists())
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                self.assertEqual(manifest["video_id"], "UXqq0ZvbOnk")
                self.assertEqual(manifest["source_type"], "youtube")
                self.assertEqual(len(manifest["segments"]), 1)

    # 7. Bloques de 360 segundos
    def test_07_blocks_of_360_seconds(self) -> None:
        self.assertEqual(ya.build_time_blocks(720.0, chunk_sec=360), [(0, 360), (360, 720)])
        self.assertEqual(ya.build_time_blocks(1440.0, chunk_sec=360), [(0, 360), (360, 720), (720, 1080), (1080, 1440)])

    # 8. Continuidad entre bloques
    @patch("src.youtube_adapter.record_gemini_usage")
    @patch("src.youtube_adapter.check_gemini_quota_before_call")
    def test_08_narrative_continuity_across_blocks(self, _mock_check: MagicMock, _mock_record: MagicMock) -> None:
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [
            _make_fake_response(
                summary="Hana encuentra un mapa antiguo en la biblioteca.",
                characters=["Hana", "Kenji"],
                segments=[
                    {
                        "start_time": "00:20.0",
                        "end_time": "00:25.0",
                        "type": "ad",
                        "speaker_id": "AD",
                        "character_name": "Narrador",
                        "voice_profile": "narrator_ad",
                        "text": "Hana sostiene el mapa antiguo.",
                    }
                ],
            ),
            _make_fake_response(
                summary="Hana y Kenji salen al bosque siguiendo el mapa.",
                characters=["Hana", "Kenji", "Sora"],
                segments=[
                    {
                        "start_time": "06:15.0",
                        "end_time": "06:21.0",
                        "type": "ad",
                        "speaker_id": "AD",
                        "character_name": "Narrador",
                        "voice_profile": "narrator_ad",
                        "text": "Kenji señala un sendero entre los árboles.",
                    }
                ],
            ),
        ]

        script, _, _ = ya.analyze_youtube_direct_url(
            "https://www.youtube.com/watch?v=UvvW8r12CeY",
            mode="ad",
            duration_override_sec=700.0,
            client_override=fake_client,
        )
        self.assertEqual(len(script.segments), 2)
        second_call_prompt = fake_client.models.generate_content.call_args_list[1].kwargs["contents"][1]
        self.assertIn("Hana encuentra un mapa antiguo", second_call_prompt)
        self.assertIn("Hana, Kenji", second_call_prompt)
        self.assertIn("Hana encuentra un mapa antiguo", script.summary)
        self.assertIn("salen al bosque", script.summary)

    # 9. Conversión MM:SS.s
    def test_09_parse_mmss_deterministic(self) -> None:
        self.assertEqual(ya.parse_mmss_to_seconds("00:05.5"), 5.5)
        self.assertEqual(ya.parse_mmss_to_seconds("06:07.0"), 367.0)
        self.assertEqual(ya.parse_mmss_to_seconds("23:59.25"), 1439.25)
        self.assertEqual(ya.parse_mmss_to_seconds("01:02:03.5"), 3723.5)

    # 10. Timestamps inválidos
    def test_10_invalid_timestamps_rejected(self) -> None:
        for bad in ["607.0", "120", "01:65.0", "abc", "", "12:34:56:78", "-00:05"]:
            self.assertIsNone(ya.parse_mmss_to_seconds(bad), f"Debió rechazar {bad!r}")

    # 11. Segmentos fuera de rango y malformados
    def test_11_out_of_range_and_malformed_segments_dropped(self) -> None:
        raw = [
            ya.DirectBlockSegment(start_time="607.0", end_time="610.0", type="ad", text="Malformado float"),
            ya.DirectBlockSegment(start_time="00:20.0", end_time="00:15.0", type="ad", text="End menor que start"),
            ya.DirectBlockSegment(start_time="15:00.0", end_time="15:05.0", type="ad", text="Fuera de bloque 0-360"),
            ya.DirectBlockSegment(start_time="00:10.0", end_time="00:14.0", type="ad", text="Segmento válido."),
        ]
        segs, dropped = ya.normalize_and_validate_block_segments(
            raw, block_start_sec=0.0, block_end_sec=360.0, mode="ad"
        )
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0].start_sec, 10.0)
        self.assertEqual(dropped, 3)

    # 12. Bloque final parcial (<360s)
    def test_12_final_partial_block(self) -> None:
        blocks = ya.build_time_blocks(500.0, chunk_sec=360)
        self.assertEqual(blocks, [(0, 360), (360, 500)])

    # 13. Error 403 (detiene inmediatamente, sin fallback ni reintento)
    @patch("src.youtube_adapter.check_gemini_quota_before_call")
    def test_13_error_403_permission_denied(self, _mock_check: MagicMock) -> None:
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = RuntimeError("403 PERMISSION_DENIED: private video")
        with self.assertRaises(ya.YouTubeAdapterError) as ctx:
            ya.analyze_youtube_direct_url(
                "https://www.youtube.com/watch?v=UXqq0ZvbOnk",
                duration_override_sec=100.0,
                client_override=fake_client,
            )
        self.assertEqual(ctx.exception.category, "video_restricted")
        self.assertEqual(fake_client.models.generate_content.call_count, 1)

    # 14. Error 400 (distingue empty_media_400 e invalid_argument_400)
    @patch("src.youtube_adapter.check_gemini_quota_before_call")
    def test_14_error_400_classification(self, _mock_check: MagicMock) -> None:
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = RuntimeError(
            "400 INVALID_ARGUMENT: The input media is empty, corrupted, or malformed."
        )
        with self.assertRaises(ya.YouTubeAdapterError) as ctx:
            ya.analyze_youtube_direct_url(
                "https://www.youtube.com/watch?v=UXqq0ZvbOnk",
                duration_override_sec=100.0,
                client_override=fake_client,
            )
        self.assertEqual(ctx.exception.category, "empty_media_400")

        fake_client.models.generate_content.side_effect = RuntimeError("400 INVALID_ARGUMENT: invalid fps value")
        with self.assertRaises(ya.YouTubeAdapterError) as ctx2:
            ya.analyze_youtube_direct_url(
                "https://www.youtube.com/watch?v=UXqq0ZvbOnk",
                duration_override_sec=100.0,
                client_override=fake_client,
            )
        self.assertEqual(ctx2.exception.category, "invalid_argument_400")

    # 15. Error 429 con backoff y reintento limitado
    @patch("src.youtube_adapter.time.sleep")
    @patch("src.youtube_adapter.record_gemini_usage")
    @patch("src.youtube_adapter.check_gemini_quota_before_call")
    def test_15_error_429_retries_then_succeeds(self, _mock_check: MagicMock, _mock_rec: MagicMock, mock_sleep: MagicMock) -> None:
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [
            RuntimeError("429 RESOURCE_EXHAUSTED"),
            _make_fake_response(
                segments=[{"start_time": "00:05.0", "end_time": "00:09.0", "type": "ad", "text": "Recuperado tras 429."}]
            ),
        ]
        script, _, _ = ya.analyze_youtube_direct_url(
            "https://www.youtube.com/watch?v=UXqq0ZvbOnk",
            mode="ad",
            duration_override_sec=90.0,
            max_retries=3,
            client_override=fake_client,
        )
        self.assertEqual(len(script.segments), 1)
        self.assertEqual(fake_client.models.generate_content.call_count, 2)
        mock_sleep.assert_called_once()

    # 16. Error 503 con backoff y reintento limitado
    @patch("src.youtube_adapter.time.sleep")
    @patch("src.youtube_adapter.record_gemini_usage")
    @patch("src.youtube_adapter.check_gemini_quota_before_call")
    def test_16_error_503_retries_then_succeeds(self, _mock_check: MagicMock, _mock_rec: MagicMock, mock_sleep: MagicMock) -> None:
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [
            RuntimeError("503 UNAVAILABLE: high demand"),
            _make_fake_response(
                segments=[{"start_time": "00:05.0", "end_time": "00:09.0", "type": "ad", "text": "Recuperado tras 503."}]
            ),
        ]
        script, _, _ = ya.analyze_youtube_direct_url(
            "https://www.youtube.com/watch?v=UXqq0ZvbOnk",
            mode="ad",
            duration_override_sec=90.0,
            max_retries=3,
            client_override=fake_client,
        )
        self.assertEqual(len(script.segments), 1)
        mock_sleep.assert_called_once()

    # 17. Timeout con reintento limitado
    @patch("src.youtube_adapter.time.sleep")
    @patch("src.youtube_adapter.record_gemini_usage")
    @patch("src.youtube_adapter.check_gemini_quota_before_call")
    def test_17_timeout_retries_then_succeeds(self, _mock_check: MagicMock, _mock_rec: MagicMock, mock_sleep: MagicMock) -> None:
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [
            TimeoutError("Request timed out"),
            _make_fake_response(
                segments=[{"start_time": "00:10.0", "end_time": "00:14.0", "type": "ad", "text": "Recuperado tras timeout."}]
            ),
        ]
        script, _, _ = ya.analyze_youtube_direct_url(
            "https://www.youtube.com/watch?v=UXqq0ZvbOnk",
            mode="ad",
            duration_override_sec=90.0,
            max_retries=2,
            client_override=fake_client,
        )
        self.assertEqual(len(script.segments), 1)
        mock_sleep.assert_called_once()

    # 18. API key inválida detiene inmediatamente
    @patch("src.youtube_adapter.check_gemini_quota_before_call")
    def test_18_api_key_invalid_stops_immediately(self, _mock_check: MagicMock) -> None:
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = RuntimeError("400 API_KEY_INVALID: API key not valid")
        with self.assertRaises(ya.YouTubeAdapterError) as ctx:
            ya.analyze_youtube_direct_url(
                "https://www.youtube.com/watch?v=UXqq0ZvbOnk",
                duration_override_sec=90.0,
                client_override=fake_client,
            )
        self.assertEqual(ctx.exception.category, "api_key_invalid")
        self.assertEqual(fake_client.models.generate_content.call_count, 1)

    # 19. Fallback de modelo ante 404
    @patch("src.youtube_adapter.record_gemini_usage")
    @patch("src.youtube_adapter.check_gemini_quota_before_call")
    def test_19_model_fallback_on_404(self, _mock_check: MagicMock, _mock_rec: MagicMock) -> None:
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [
            RuntimeError("404 NOT_FOUND: model gemini-3.5-flash-lite is no longer available"),
            _make_fake_response(
                segments=[{"start_time": "00:05.0", "end_time": "00:09.0", "type": "ad", "text": "Fallback exitoso."}]
            ),
        ]
        script, _, model_used = ya.analyze_youtube_direct_url(
            "https://www.youtube.com/watch?v=UXqq0ZvbOnk",
            mode="ad",
            duration_override_sec=90.0,
            client_override=fake_client,
        )
        self.assertEqual(model_used, "gemini-3.5-flash")
        self.assertEqual(len(script.segments), 1)
        models_tried = [c.kwargs["model"] for c in fake_client.models.generate_content.call_args_list]
        self.assertEqual(models_tried, ["gemini-3.5-flash-lite", "gemini-3.5-flash"])

    # 20. Registro de tokens (exactamente una vez por respuesta)
    @patch("src.youtube_adapter.record_gemini_usage")
    @patch("src.youtube_adapter.check_gemini_quota_before_call")
    def test_20_token_usage_recorded_once_per_response(self, _mock_check: MagicMock, mock_rec: MagicMock) -> None:
        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = _make_fake_response(
            prompt_tokens=15000,
            output_tokens=1200,
            segments=[{"start_time": "00:03.0", "end_time": "00:07.0", "type": "ad", "text": "Prueba tokens."}],
        )
        ya.analyze_youtube_direct_url(
            "https://www.youtube.com/watch?v=UXqq0ZvbOnk",
            mode="ad",
            duration_override_sec=90.0,
            client_override=fake_client,
        )
        mock_rec.assert_called_once_with(15000, 1200, 16200, model="gemini-3.5-flash-lite")

    # 21. Compatibilidad EpisodeScript
    @patch("src.youtube_adapter.record_gemini_usage")
    @patch("src.youtube_adapter.check_gemini_quota_before_call")
    def test_21_episode_script_compatibility(self, _mock_check: MagicMock, _mock_rec: MagicMock) -> None:
        fake_client = MagicMock()
        fake_client.models.generate_content.return_value = _make_fake_response(
            segments=[
                {
                    "start_time": "00:04.0",
                    "end_time": "00:08.5",
                    "type": "ad",
                    "speaker_id": "AD",
                    "character_name": "Narrador",
                    "voice_profile": "narrator_ad",
                    "emotion": "neutral",
                    "text": "Un tren cruza el puente.",
                },
                {
                    "start_time": "00:10.0",
                    "end_time": "00:13.0",
                    "type": "dialogue",
                    "speaker_id": "P1",
                    "character_name": "Ana",
                    "voice_profile": "female_young",
                    "emotion": "excited",
                    "text": "¡Llegamos a tiempo!",
                },
            ]
        )
        script, _, _ = ya.analyze_youtube_direct_url(
            "https://www.youtube.com/watch?v=UXqq0ZvbOnk",
            mode="both",
            duration_override_sec=90.0,
            client_override=fake_client,
        )
        self.assertIsInstance(script, EpisodeScript)
        self.assertEqual(len(script.segments), 2)
        self.assertIsInstance(script.segments[0], Segment)
        self.assertEqual(script.segments[0].type, "ad")
        self.assertEqual(script.segments[1].type, "dialogue")

    # 22. Compatibilidad manifest.json
    def test_22_manifest_json_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "overlay"
            script = EpisodeScript(
                summary="Resumen del video.",
                segments=[
                    Segment(
                        type="ad",
                        start_sec=5.0,
                        end_sec=9.0,
                        speaker_id="AD",
                        character_name="Narrador",
                        voice_profile="narrator_ad",
                        emotion="neutral",
                        text="Un gato duerme en la ventana.",
                    )
                ],
            )
            manifest_path = export_overlay_package(
                out_dir,
                raw_input="https://www.youtube.com/watch?v=UXqq0ZvbOnk",
                title="Video Prueba",
                duration_sec=120.0,
                mode="ad",
                script=script,
                voice_wavs={},
                clips_by_track={},
            )
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            for key in ("schema_version", "video_id", "source_type", "source_url", "title", "summary", "duration_sec", "language", "mode", "default_track", "tracks", "ducking_by_track", "segments"):
                self.assertIn(key, data)
            self.assertEqual(data["video_id"], "UXqq0ZvbOnk")
            self.assertEqual(data["source_type"], "youtube")
            self.assertEqual(len(data["segments"]), 1)

    # 23. Conservación del flujo de archivos locales en main.py
    def test_23_local_file_flow_preserved(self) -> None:
        import main as backend_main

        with tempfile.TemporaryDirectory() as tmp:
            fake_video = Path(tmp) / "local_clip.mp4"
            fake_video.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")
            out_dir = Path(tmp) / "out"
            overlay_dir = Path(tmp) / "pkg"
            fake_script = EpisodeScript(
                summary="Video local.",
                segments=[
                    Segment(
                        type="ad",
                        start_sec=2.0,
                        end_sec=5.0,
                        speaker_id="AD",
                        character_name="Narrador",
                        voice_profile="narrator_ad",
                        emotion="neutral",
                        text="Escena inicial local.",
                    )
                ],
            )
            argv = [
                "main.py",
                "--input",
                str(fake_video),
                "--mode",
                "ad",
                "--export-overlay",
                "--tts-provider",
                "device",
                "--output-dir",
                str(out_dir),
                "--output-file",
                str(overlay_dir),
            ]
            with patch.object(sys, "argv", argv), \
                 patch.object(backend_main, "analyze_youtube_direct_url", side_effect=AssertionError("No debe usarse para archivos locales")), \
                 patch.object(backend_main, "get_media_duration", return_value=30.0), \
                 patch.object(backend_main, "detect_speech_intervals_vad", return_value=[]), \
                 patch.object(backend_main, "analyze_video_chunked", return_value=fake_script) as mock_local_analyze:
                rc = backend_main.main()
                self.assertEqual(rc, 0)
                mock_local_analyze.assert_called_once()
                manifest = json.loads((overlay_dir / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(manifest["source_type"], "local")

    # 24 y 25. Conservación de /jobs/upload y cancelación de trabajos en server.py
    def test_24_and_25_server_upload_and_cancellation_preserved(self) -> None:
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as tmp:
            os.environ["SONORA_STATE_DB"] = str(Path(tmp) / "state.db")
            os.environ["SONORA_ALLOW_LEGACY_PUBLIC_JOBS"] = "0"
            import importlib
            import server as srv
            importlib.reload(srv)
            srv.CACHE_ROOT = Path(tmp) / "cache"
            srv.JOBS_WORK_ROOT = Path(tmp) / "jobs"
            srv.CACHE_ROOT.mkdir(parents=True, exist_ok=True)
            srv.JOBS_WORK_ROOT.mkdir(parents=True, exist_ok=True)

            client = TestClient(srv.app)
            reg = client.post("/auth/register", json={"app_version": "0.2.1-beta"})
            self.assertEqual(reg.status_code, 200)
            creds = reg.json()
            headers = {
                "X-Client-Id": creds["client_id"],
                "Authorization": f"Bearer {creds['client_secret']}",
            }

            # 24. /jobs/upload con archivo MP4 válido (sin ejecutar pipeline real)
            with patch.object(srv._EXECUTOR, "submit", return_value=MagicMock()):
                mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 2048
                up = client.post(
                    "/jobs/upload?mode=ad&tts_provider=device",
                    headers={
                        **headers,
                        "Content-Type": "video/mp4",
                        "X-Filename": "clip_prueba.mp4",
                    },
                    content=mp4_bytes,
                )
                self.assertEqual(up.status_code, 200, up.text)
                job_id = up.json()["job_id"]
                self.assertEqual(up.json()["status"], "queued")

                # 25. Cancelación del trabajo encolado
                cancel = client.post(f"/jobs/{job_id}/cancel", headers=headers)
                self.assertEqual(cancel.status_code, 200, cancel.text)
                self.assertEqual(cancel.json()["status"], "cancelled")

    # 26. Perfiles de voz coherentes, respaldo neutral y consistencia entre bloques
    @patch("src.youtube_adapter.record_gemini_usage")
    @patch("src.youtube_adapter.check_gemini_quota_before_call")
    def test_26_voice_profile_classification_and_cross_block_consistency(self, _mc: MagicMock, _mr: MagicMock) -> None:
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [
            _make_fake_response(
                characters=["Anciano", "Celia"],
                segments=[
                    {
                        "start_time": "00:10.0",
                        "end_time": "00:14.0",
                        "type": "dialogue",
                        "character_name": "Anciano",
                        "voice_profile": "male_adult",
                        "text": "Debemos proteger el laboratorio.",
                    },
                    {
                        "start_time": "00:16.0",
                        "end_time": "00:20.0",
                        "type": "dialogue",
                        "character_name": "Celia",
                        "voice_profile": "female_young",
                        "text": "Entendido, ya voy para allá.",
                    },
                    {
                        "start_time": "00:22.0",
                        "end_time": "00:25.0",
                        "type": "dialogue",
                        "character_name": "Voz Misteriosa",
                        "voice_profile": "narrator_ad",  # inválido para diálogo -> debe usar respaldo neutral
                        "text": "Escuchen con atención.",
                    },
                ],
            ),
            _make_fake_response(
                characters=["Anciano"],
                segments=[
                    {
                        "start_time": "06:10.0",
                        "end_time": "06:14.0",
                        "type": "dialogue",
                        "character_name": "Anciano",
                        "voice_profile": "female_young",  # inconsistente en bloque 2 -> debe conservar male_adult
                        "text": "Todo está bajo control.",
                    }
                ],
            ),
        ]
        script, _, _ = ya.analyze_youtube_direct_url(
            "https://www.youtube.com/watch?v=R6MlUcmOul8",
            mode="dub",
            duration_override_sec=700.0,
            client_override=fake_client,
        )
        by_char = [(s.character_name, s.voice_profile) for s in script.segments]
        self.assertEqual(by_char[0], ("Anciano", "male_adult"))
        self.assertEqual(by_char[1], ("Celia", "female_young"))
        self.assertEqual(by_char[2], ("Voz Misteriosa", "narrator_story"))
        self.assertEqual(by_char[3], ("Anciano", "male_adult"))

    # 27. Detección y reparación de diálogos en inglés sin traducir (conservando nombres propios)
    @patch("src.youtube_adapter.record_gemini_usage")
    @patch("src.youtube_adapter.check_gemini_quota_before_call")
    def test_27_detect_untranslated_english_and_repair(self, _mc: MagicMock, _mr: MagicMock) -> None:
        self.assertTrue(ya.detect_untranslated_english("Look, Celia, we have to follow our passions."))
        self.assertFalse(ya.detect_untranslated_english("Celia usa Blender y Fourier en Ámsterdam."))
        self.assertFalse(ya.detect_untranslated_english("¡Hola, Celia!"))

        fake_client = MagicMock()
        repair_resp = SimpleNamespace(
            text=json.dumps({"items": [{"index": 0, "translated_text": "Mira, Celia, tenemos que seguir nuestras pasiones."}]}),
            usage_metadata=SimpleNamespace(prompt_token_count=100, candidates_token_count=20, total_token_count=120),
        )
        fake_client.models.generate_content.side_effect = [
            _make_fake_response(
                segments=[
                    {
                        "start_time": "00:10.0",
                        "end_time": "00:14.0",
                        "type": "dialogue",
                        "character_name": "Joven",
                        "voice_profile": "male_young",
                        "text": "Look, Celia, we have to follow our passions.",
                    }
                ]
            ),
            repair_resp,
        ]
        script, _, _ = ya.analyze_youtube_direct_url(
            "https://www.youtube.com/watch?v=R6MlUcmOul8",
            mode="dub",
            duration_override_sec=120.0,
            client_override=fake_client,
        )
        self.assertEqual(script.segments[0].text, "Mira, Celia, tenemos que seguir nuestras pasiones.")
        self.assertFalse(ya.detect_untranslated_english(script.segments[0].text))

    # 28. Solapamientos residuales en modo device resueltos sin recortar texto
    def test_28_resolve_overlaps_device_mode_eliminates_residual_overlaps(self) -> None:
        from src.tts import _resolve_overlaps

        clips = [
            {"type": "dialogue", "start_sec": 10.0, "end_sec": 14.5, "duration_sec": 4.5, "speaker_id": "P1", "character_name": "A", "voice_profile": "male_adult", "emotion": "neutral", "is_thought": False, "text": "Primera frase larga de prueba en español mexicano."},
            {"type": "dialogue", "start_sec": 11.2, "end_sec": 14.0, "duration_sec": 2.8, "speaker_id": "P2", "character_name": "B", "voice_profile": "female_young", "emotion": "neutral", "is_thought": False, "text": "Segunda frase justo después."},
            {"type": "dialogue", "start_sec": 12.5, "end_sec": 15.0, "duration_sec": 2.5, "speaker_id": "P1", "character_name": "A", "voice_profile": "male_adult", "emotion": "neutral", "is_thought": False, "text": "Tercera frase continua."},
        ]
        aligned = _resolve_overlaps(clips, retempo_files=False)
        self.assertEqual(len(aligned), 3)
        for i in range(len(aligned) - 1):
            self.assertLessEqual(aligned[i]["start_sec"] + aligned[i]["duration_sec"], aligned[i + 1]["start_sec"] + 0.01)
        # No se eliminó ni recortó ninguna palabra
        self.assertEqual(aligned[0]["text"], "Primera frase larga de prueba en español mexicano.")

    # 29. Registro de motivos de descarte y acotamiento estricto a duración del video
    def test_29_drop_reasons_and_video_duration_clamping(self) -> None:
        reasons: dict[str, int] = {}
        raw = [
            ya.DirectBlockSegment(start_time="607.0", end_time="610.0", type="ad", text="Float inválido"),
            ya.DirectBlockSegment(start_time="00:20.0", end_time="00:15.0", type="ad", text="Rango invertido"),
            ya.DirectBlockSegment(start_time="00:55.0", end_time="01:05.0", type="ad", text="Excede fin de video"),
        ]
        segs, dropped = ya.normalize_and_validate_block_segments(
            raw,
            block_start_sec=0.0,
            block_end_sec=60.0,
            mode="ad",
            video_duration_sec=60.0,
            drop_reasons_out=reasons,
        )
        self.assertEqual(dropped, 2)
        self.assertEqual(reasons.get("malformed_timestamp"), 1)
        self.assertEqual(reasons.get("negative_or_inverted_range"), 1)
        self.assertEqual(len(segs), 1)
        self.assertLessEqual(segs[0].end_sec, 60.0)

    # 30. Detección de bloques incompletos por datos inválidos vs bloque final corto vacío
    @patch("src.youtube_adapter.record_gemini_usage")
    @patch("src.youtube_adapter.check_gemini_quota_before_call")
    def test_30_incomplete_blocks_detected_and_reported(self, _mc: MagicMock, _mr: MagicMock) -> None:
        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = [
            _make_fake_response(
                segments=[{"start_time": "00:10.0", "end_time": "00:14.0", "type": "ad", "text": "Bloque 1 válido."}]
            ),
            _make_fake_response(
                segments=[{"start_time": "bad_ts", "end_time": "bad_ts2", "type": "ad", "text": "Bloque 2 corrupto."}]
            ),
        ]
        with self.assertRaises(ya.YouTubeAdapterError) as ctx:
            ya.analyze_youtube_direct_url(
                "https://www.youtube.com/watch?v=UvvW8r12CeY",
                mode="ad",
                duration_override_sec=700.0,
                client_override=fake_client,
            )
        self.assertEqual(ctx.exception.category, "incomplete_blocks")

    # 31. Ruta TTS cloud en main.py invoca get_active_tts_provider() sin args y detecta fallo de TTS
    def test_31_tts_cloud_branch_invokes_provider_correctly_and_handles_empty_clips(self) -> None:
        import main as backend_main

        fake_script = EpisodeScript(
            summary="Resumen cloud.",
            segments=[
                Segment(
                    type="ad",
                    start_sec=2.0,
                    end_sec=6.0,
                    speaker_id="AD",
                    character_name="Narrador",
                    voice_profile="narrator_ad",
                    emotion="neutral",
                    text="Prueba de síntesis cloud.",
                )
            ],
        )
        fake_info = ya.YouTubeVideoInfo(
            video_id="UXqq0ZvbOnk",
            canonical_url="https://www.youtube.com/watch?v=UXqq0ZvbOnk",
            title="Video Cloud",
            duration_sec=60.0,
            duration_source="override",
        )
        with tempfile.TemporaryDirectory() as tmp:
            argv = [
                "main.py",
                "--input",
                "https://www.youtube.com/watch?v=UXqq0ZvbOnk",
                "--mode",
                "ad",
                "--export-overlay",
                "--tts-provider",
                "edge",
                "--output-dir",
                str(Path(tmp) / "out"),
                "--output-file",
                str(Path(tmp) / "pkg"),
            ]
            with patch.object(sys, "argv", argv), \
                 patch.object(backend_main, "analyze_youtube_direct_url", return_value=(fake_script, fake_info, "gemini-3.5-flash-lite")), \
                 patch.object(backend_main, "get_active_tts_provider", return_value=("edge", None, None)) as mock_prov, \
                 patch.object(backend_main, "synthesize_segments", return_value=[]) as mock_synth:
                with self.assertRaises(RuntimeError) as ctx:
                    backend_main.main()
                mock_prov.assert_called_once_with()
                mock_synth.assert_called_once()
                self.assertIn("[tts:edge]", str(ctx.exception))

    # 32. Metadatos vía YouTube Data API v3 (éxito y video no disponible items=[])
    def test_32_metadata_youtube_data_api_v3_success_and_unavailable(self) -> None:
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {
            "items": [
                {
                    "snippet": {"title": "Video Oficial"},
                    "contentDetails": {"duration": "PT24M47S"},
                }
            ]
        }
        with patch.dict(os.environ, {"YOUTUBE_API_KEY": "fake_secret_yt_key_123"}), \
             patch("src.youtube_adapter.requests.get", return_value=ok_resp) as mock_get:
            info = ya.fetch_youtube_metadata_no_ytdlp("r6sGWTCMz2k", "https://www.youtube.com/watch?v=r6sGWTCMz2k")
            self.assertEqual(info.duration_sec, 1487.0)
            self.assertEqual(info.duration_source, "youtube_data_api_v3")
            self.assertEqual(info.title, "Video Oficial")
            mock_get.assert_called_once()

        empty_resp = MagicMock(status_code=200)
        empty_resp.json.return_value = {"items": []}
        with patch.dict(os.environ, {"YOUTUBE_API_KEY": "fake_secret_yt_key_123"}), \
             patch("src.youtube_adapter.requests.get", return_value=empty_resp):
            with self.assertRaises(ya.YouTubeAdapterError) as ctx:
                ya.fetch_youtube_metadata_no_ytdlp("jcG7KS7sPwl", "https://www.youtube.com/watch?v=jcG7KS7sPwl")
            self.assertEqual(ctx.exception.category, "video_restricted")
            self.assertNotIn("fake_secret_yt_key_123", str(ctx.exception))

    # 33. Metadatos Data API v3: clave inválida y cuota agotada (sin exponer clave)
    def test_33_metadata_youtube_data_api_auth_and_quota_errors(self) -> None:
        bad_key_resp = MagicMock(status_code=400, text='{"error":{"errors":[{"reason":"keyInvalid"}]}}')
        with patch.dict(os.environ, {"YOUTUBE_API_KEY": "super_secret_invalid_key"}), \
             patch("src.youtube_adapter.requests.get", return_value=bad_key_resp):
            with self.assertRaises(ya.YouTubeAdapterError) as ctx:
                ya.fetch_youtube_metadata_no_ytdlp("UXqq0ZvbOnk", "https://www.youtube.com/watch?v=UXqq0ZvbOnk")
            self.assertEqual(ctx.exception.category, "youtube_api_key_invalid")
            self.assertNotIn("super_secret_invalid_key", str(ctx.exception))

        quota_resp = MagicMock(status_code=403, text='{"error":{"errors":[{"reason":"quotaExceeded"}]}}')
        oembed_ok = MagicMock(status_code=200)
        oembed_ok.json.return_value = {"title": "Demo"}
        watch_empty = MagicMock(status_code=200, url="https://www.youtube.com/watch?v=UXqq0ZvbOnk", text="<html></html>")
        with patch.dict(os.environ, {"YOUTUBE_API_KEY": "super_secret_quota_key"}), \
             patch("src.youtube_adapter.requests.get", side_effect=[quota_resp, oembed_ok, watch_empty]):
            with self.assertRaises(ya.YouTubeAdapterError) as ctx2:
                ya.fetch_youtube_metadata_no_ytdlp("UXqq0ZvbOnk", "https://www.youtube.com/watch?v=UXqq0ZvbOnk")
            self.assertEqual(ctx2.exception.category, "youtube_api_quota")
            self.assertNotIn("super_secret_quota_key", str(ctx2.exception))

    # 34. Respaldo HTML: lengthSeconds numérico, meta itemprop="duration" y approxDurationMs
    def test_34_metadata_html_fallback_extractors(self) -> None:
        d1, s1 = ya._extract_duration_from_watch_html('{"videoDetails":{"lengthSeconds":263}}')
        self.assertEqual((d1, s1), (263.0, "youtube_watch_length_seconds"))

        d2, s2 = ya._extract_duration_from_watch_html('<meta itemprop="duration" content="PT4M23S">')
        self.assertEqual((d2, s2), (263.0, "youtube_watch_meta_iso8601"))

        d3, s3 = ya._extract_duration_from_watch_html('{"approxDurationMs":"262707"}')
        self.assertEqual((d3, s3), (263.0, "youtube_watch_approx_duration_ms"))

    # 35. Clasificación de errores: video no disponible, bloqueo datacenter, timeout, HTTP y duration_unknown
    def test_35_metadata_error_classification_unavailable_blocked_timeout_http_unknown(self) -> None:
        import requests as req_lib

        with patch.dict(os.environ, {"YOUTUBE_API_KEY": ""}):
            # a) playabilityStatus=ERROR -> video_restricted
            oe_400 = MagicMock(status_code=400)
            pg_err = MagicMock(
                status_code=200,
                url="https://www.youtube.com/watch?v=jcG7KS7sPwl",
                text='{"playabilityStatus":{"status":"ERROR","reason":"Este video no está disponible."}}',
            )
            with patch("src.youtube_adapter.requests.get", side_effect=[oe_400, pg_err]):
                with self.assertRaises(ya.YouTubeAdapterError) as ctx:
                    ya.fetch_youtube_metadata_no_ytdlp("jcG7KS7sPwl", "https://www.youtube.com/watch?v=jcG7KS7sPwl")
                self.assertEqual(ctx.exception.category, "video_restricted")

            # b) LOGIN_REQUIRED / consent -> youtube_metadata_blocked
            oe_200 = MagicMock(status_code=200)
            oe_200.json.return_value = {"title": "Video Publico"}
            pg_login = MagicMock(
                status_code=200,
                url="https://www.youtube.com/watch?v=UXqq0ZvbOnk",
                text='{"playabilityStatus":{"status":"LOGIN_REQUIRED","reason":"Sign in to confirm you are not a bot"}}',
            )
            with patch("src.youtube_adapter.requests.get", side_effect=[oe_200, pg_login]):
                with self.assertRaises(ya.YouTubeAdapterError) as ctx:
                    ya.fetch_youtube_metadata_no_ytdlp("UXqq0ZvbOnk", "https://www.youtube.com/watch?v=UXqq0ZvbOnk")
                self.assertEqual(ctx.exception.category, "youtube_metadata_blocked")

            # c) Timeout -> timeout
            with patch("src.youtube_adapter.requests.get", side_effect=[oe_200, req_lib.Timeout("timed out")]):
                with self.assertRaises(ya.YouTubeAdapterError) as ctx:
                    ya.fetch_youtube_metadata_no_ytdlp("UXqq0ZvbOnk", "https://www.youtube.com/watch?v=UXqq0ZvbOnk")
                self.assertEqual(ctx.exception.category, "timeout")

            # d) HTTP 503 -> http_error
            pg_503 = MagicMock(status_code=503, url="https://www.youtube.com/watch?v=UXqq0ZvbOnk", text="")
            with patch("src.youtube_adapter.requests.get", side_effect=[oe_200, pg_503]):
                with self.assertRaises(ya.YouTubeAdapterError) as ctx:
                    ya.fetch_youtube_metadata_no_ytdlp("UXqq0ZvbOnk", "https://www.youtube.com/watch?v=UXqq0ZvbOnk")
                self.assertEqual(ctx.exception.category, "http_error")

            # e) HTML 200 sin metadatos de duración ni bloqueo -> duration_unknown
            pg_empty = MagicMock(status_code=200, url="https://www.youtube.com/watch?v=UXqq0ZvbOnk", text="<html><body>empty</body></html>")
            with patch("src.youtube_adapter.requests.get", side_effect=[oe_200, pg_empty]):
                with self.assertRaises(ya.YouTubeAdapterError) as ctx:
                    ya.fetch_youtube_metadata_no_ytdlp("UXqq0ZvbOnk", "https://www.youtube.com/watch?v=UXqq0ZvbOnk")
                self.assertEqual(ctx.exception.category, "duration_unknown")


if __name__ == "__main__":
    unittest.main()
