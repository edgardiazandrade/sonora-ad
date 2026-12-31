"""Pruebas unitarias de Fase 15B.1: propagación de modalidad extended_ad hacia Gemini (sin llamadas reales)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from server import CreateJobRequest
from src.youtube_adapter import DirectBlockResponse, DirectBlockSegment, _build_block_prompt, analyze_youtube_direct_url


class _FakeModels:
    def __init__(self) -> None:
        self.captured_prompts: list[str] = []

    def generate_content(self, *, model, contents, config):  # noqa: ANN001, ANN201
        self.captured_prompts.append(str(contents[1]))
        payload = DirectBlockResponse(
            summary_es_mx="Resumen de prueba.",
            audio_is_spanish=False,
            characters_identified=["Narrador"],
            segments=[
                DirectBlockSegment(
                    start_time="00:05.0",
                    end_time="00:08.0",
                    type="ad",
                    speaker_id="AD",
                    character_name="Narrador",
                    voice_profile="narrator_ad",
                    text="Una puerta se abre lentamente.",
                )
            ],
        )
        return SimpleNamespace(
            text=payload.model_dump_json(),
            usage_metadata=SimpleNamespace(prompt_token_count=10, candidates_token_count=10, total_token_count=20),
        )


class _FakeClient:
    def __init__(self) -> None:
        self.models = _FakeModels()


class ExtendedAdGeminiTests(unittest.TestCase):
    def test_build_block_prompt_distinguishes_normal_and_extended_ad(self) -> None:
        prompt_normal = _build_block_prompt(
            mode="both",
            block_start_sec=0,
            block_end_sec=120,
            prior_summary="",
            prior_characters=[],
            general_video=True,
            extended_ad=False,
        )
        prompt_extended = _build_block_prompt(
            mode="both",
            block_start_sec=0,
            block_end_sec=120,
            prior_summary="",
            prior_characters=[],
            general_video=True,
            extended_ad=True,
        )
        self.assertIn("NORMAL (extended_ad=false)", prompt_normal)
        self.assertIn("is_silent_gap=true", prompt_normal)
        self.assertIn("EXTENDIDA (extended_ad=true)", prompt_extended)
        self.assertIn("pausa automática del video", prompt_extended)

    def test_analyze_youtube_direct_url_passes_extended_ad_without_real_gemini_call(self) -> None:
        fake_client = _FakeClient()
        with (
            patch("src.youtube_adapter.check_gemini_quota_before_call"),
            patch("src.youtube_adapter.record_gemini_usage") as mock_record,
        ):
            script, _, _ = analyze_youtube_direct_url(
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                mode="both",
                extended_ad=True,
                duration_override_sec=60.0,
                title_override="Demo",
                client_override=fake_client,  # type: ignore[arg-type]
            )
        self.assertEqual(len(fake_client.models.captured_prompts), 1)
        self.assertIn("EXTENDIDA (extended_ad=true)", fake_client.models.captured_prompts[0])
        self.assertEqual(len(script.segments), 1)
        mock_record.assert_called_once()

    def test_create_job_request_defaults_extended_ad_false_and_accepts_true(self) -> None:
        req_default = CreateJobRequest(url="https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        req_ext = CreateJobRequest(url="https://www.youtube.com/watch?v=dQw4w9WgXcQ", extended_ad=True)
        self.assertFalse(req_default.extended_ad)
        self.assertTrue(req_ext.extended_ad)


if __name__ == "__main__":
    unittest.main()
