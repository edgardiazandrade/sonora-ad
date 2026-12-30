"""Suite de pruebas obligatorias de seguridad, validación multimedia, rate-limit, cancelación y cuotas."""

from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

_TEST_TMP = Path(tempfile.mkdtemp(prefix="sonora_sec_tests_"))
os.environ["SONORA_STATE_DB"] = str(_TEST_TMP / "test_state.db")
os.environ["POT_PROVIDER_ENABLED"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

import server  # noqa: E402
from src.analyzer import EpisodeScript, Segment  # noqa: E402
from src.config import DEFAULT_GEMINI_MODEL, get_gemini_model_candidates, resolve_gemini_model  # noqa: E402
from src.gemini_quota import (  # noqa: E402
    GeminiQuotaLimitError,
    check_gemini_quota_before_call,
    get_daily_gemini_usage,
    record_gemini_usage,
)
from src.overlay_exporter import export_overlay_package  # noqa: E402
from src.pot_provider import classify_ytdlp_error  # noqa: E402
from src.state_store import get_job_record  # noqa: E402

# Cabecera MP4 válida (ISO BMFF con caja 'ftyp' en bytes 4..8)
VALID_MP4_BYTES = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"\x00" * 2048)


class SonoraSecurityAndPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._orig_cache_root = server.CACHE_ROOT
        cls._orig_jobs_root = server.JOBS_WORK_ROOT
        server.CACHE_ROOT = _TEST_TMP / "cache_youtube"
        server.JOBS_WORK_ROOT = _TEST_TMP / "work_jobs"
        server.CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        server.JOBS_WORK_ROOT.mkdir(parents=True, exist_ok=True)
        cls.client = TestClient(server.app)

    @classmethod
    def tearDownClass(cls) -> None:
        server.CACHE_ROOT = cls._orig_cache_root
        server.JOBS_WORK_ROOT = cls._orig_jobs_root
        shutil.rmtree(_TEST_TMP, ignore_errors=True)

    def setUp(self) -> None:
        for k in (
            "SONORA_ADMIN_TOKEN",
            "SONORA_MAX_UPLOAD_MB",
            "SONORA_ALLOW_LEGACY_PUBLIC_JOBS",
            "SONORA_TRUST_PROXY_HOPS",
            "SONORA_IP_JOB_LIMIT_PER_MIN",
            "SONORA_RATE_LIMIT_PER_MIN",
            "SONORA_REGISTER_LIMIT_PER_HOUR",
        ):
            os.environ.pop(k, None)
        with server._JOBS_LOCK:
            server._JOBS.clear()
            server._CANCELLED_JOBS.clear()
            server._ACTIVE_PROCS.clear()
            server._UPLOAD_DIRS.clear()
        with server._RATE_LOCK:
            server._RATE_BUCKETS.clear()

    def _register_client(self) -> dict[str, str]:
        r = self.client.post("/auth/register")
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        return {
            "X-Client-Id": data["client_id"],
            "Authorization": f"Bearer {data['client_secret']}",
        }

    # 1. Suplantación de identidad y credenciales inválidas / arbitrarias
    def test_01_arbitrary_id_and_spoofing_rejected(self) -> None:
        # Sin credenciales -> 401
        r0 = self.client.post("/jobs", json={"url": "https://www.youtube.com/watch?v=jNQXAC9IVRw", "mode": "ad"})
        self.assertEqual(r0.status_code, 401)

        # Identificador arbitrario NO emitido por el servidor -> 401
        r1 = self.client.post(
            "/jobs",
            headers={"X-Client-Id": "inst_inventado_1234567890", "Authorization": "Bearer secreto_falso"},
            json={"url": "https://www.youtube.com/watch?v=jNQXAC9IVRw", "mode": "ad"},
        )
        self.assertEqual(r1.status_code, 401)

        # Credencial válida pero secreto manipulado (intento de suplantar a cliente real) -> 401
        real_h = self._register_client()
        r2 = self.client.post(
            "/jobs",
            headers={"X-Client-Id": real_h["X-Client-Id"], "Authorization": "Bearer secreto_incorrecto"},
            json={"url": "https://www.youtube.com/watch?v=jNQXAC9IVRw", "mode": "ad"},
        )
        self.assertEqual(r2.status_code, 401)

    # 2. Revocación de credenciales
    def test_02_credential_revocation(self) -> None:
        os.environ["SONORA_ADMIN_TOKEN"] = "admin_secret_999"
        h = self._register_client()
        cid = h["X-Client-Id"]

        # Revocar sin token admin -> 401
        r_bad = self.client.post(f"/admin/clients/{cid}/revoke", headers={"X-Admin-Token": "wrong"})
        self.assertEqual(r_bad.status_code, 401)

        # Revocar con token admin -> 200
        r_rev = self.client.post(f"/admin/clients/{cid}/revoke", headers={"X-Admin-Token": "admin_secret_999"})
        self.assertEqual(r_rev.status_code, 200)

        # La credencial revocada ya NO puede usarse -> 401
        r_after = self.client.post(
            "/jobs",
            headers=h,
            json={"url": "https://www.youtube.com/watch?v=jNQXAC9IVRw", "mode": "ad"},
        )
        self.assertEqual(r_after.status_code, 401)

    # 3. Acceso cruzado entre usuarios (jobs, cancelación y archivos locales)
    def test_03_cross_user_isolation(self) -> None:
        owner_h = self._register_client()
        other_h = self._register_client()

        with mock.patch.object(server._EXECUTOR, "submit"):
            r_up = self.client.post(
                "/jobs/upload?filename=privado.mp4&mode=ad",
                headers={**owner_h, "Content-Type": "video/mp4"},
                content=VALID_MP4_BYTES,
            )
        self.assertEqual(r_up.status_code, 200, r_up.text)
        jid = r_up.json()["job_id"]
        vid = r_up.json()["video_id"]

        self.assertEqual(self.client.get(f"/jobs/{jid}", headers=other_h).status_code, 403)
        self.assertEqual(self.client.post(f"/jobs/{jid}/cancel", headers=other_h).status_code, 403)

        pkg_dir = server.CACHE_ROOT / vid
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "manifest.json").write_text(json.dumps({"video_id": vid, "source_type": "local"}), encoding="utf-8")

        self.assertEqual(self.client.get(f"/tracks/youtube/{vid}", headers=other_h).status_code, 403)
        self.assertEqual(self.client.get(f"/tracks/youtube/{vid}", headers=owner_h).status_code, 200)
        shutil.rmtree(server.JOBS_WORK_ROOT / f"upload_{jid}", ignore_errors=True)

    # 4. Compatibilidad APK antiguo vs nuevo (migración controlada)
    def test_04_legacy_apk_vs_new_apk_behavior(self) -> None:
        # Por defecto (seguro): APK antiguo sin credenciales recibe 401 en POST /jobs
        r_strict = self.client.post("/jobs", json={"url": "https://www.youtube.com/watch?v=jNQXAC9IVRw", "mode": "ad"})
        self.assertEqual(r_strict.status_code, 401)

        # Con ventana temporal SONORA_ALLOW_LEGACY_PUBLIC_JOBS=1:
        # YouTube público responde 200 con X-Sonora-Deprecation, pero /jobs/upload SIGUE exigiendo auth (401)
        os.environ["SONORA_ALLOW_LEGACY_PUBLIC_JOBS"] = "1"
        with mock.patch.object(server._EXECUTOR, "submit"):
            r_leg = self.client.post("/jobs", json={"url": "https://www.youtube.com/watch?v=jNQXAC9IVRw", "mode": "ad"})
        self.assertEqual(r_leg.status_code, 200)
        self.assertIn("X-Sonora-Deprecation", r_leg.headers)

        r_leg_up = self.client.post("/jobs/upload?filename=test.mp4&mode=ad", content=VALID_MP4_BYTES)
        self.assertEqual(r_leg_up.status_code, 401)

    # 5. Rotación de identificadores y rate-limit combinado por IP (no evadible con X-Forwarded-For falso)
    def test_05_ip_rate_limit_blocks_client_rotation_and_ignores_untrusted_xff(self) -> None:
        os.environ["SONORA_IP_JOB_LIMIT_PER_MIN"] = "3"
        os.environ["SONORA_TRUST_PROXY_HOPS"] = "0"  # No confiar en X-Forwarded-For falso

        with mock.patch.object(server._EXECUTOR, "submit"):
            statuses = []
            for i in range(5):
                h = self._register_client()
                # Incluso rotando cliente Y falsificando X-Forwarded-For, el límite por IP bloquea al 4.º intento
                r = self.client.post(
                    "/jobs",
                    headers={**h, "X-Forwarded-For": f"10.0.0.{i + 1}"},
                    json={"url": "https://www.youtube.com/watch?v=jNQXAC9IVRw", "mode": "ad"},
                )
                statuses.append(r.status_code)
        self.assertEqual(statuses[:3], [200, 200, 200])
        self.assertEqual(statuses[3:], [429, 429])

    # 6. Validación estricta de archivos subidos (extensión, MIME, magic bytes y limpieza)
    def test_06_upload_rejects_fake_executables_and_accepts_valid_media(self) -> None:
        h = self._register_client()
        before_dirs = set(server.JOBS_WORK_ROOT.glob("upload_*"))

        # 6a. Extensión ejecutable (.sh) -> 400
        r_sh = self.client.post(
            "/jobs/upload?filename=../../evil.sh&mode=ad",
            headers=h,
            content=b"#!/bin/sh\n" + b"X" * 2048,
        )
        self.assertEqual(r_sh.status_code, 400)

        # 6b. MIME prohibido (text/html) con extensión .mp4 -> 400
        r_mime = self.client.post(
            "/jobs/upload?filename=fake.mp4&mode=ad",
            headers={**h, "Content-Type": "text/html"},
            content=VALID_MP4_BYTES,
        )
        self.assertEqual(r_mime.status_code, 400)

        # 6c. Disfrazado de .mp4 + video/mp4 pero con magic bytes de ejecutable Windows (MZ) o PDF -> 400
        r_exe = self.client.post(
            "/jobs/upload?filename=disguised.mp4&mode=ad",
            headers={**h, "Content-Type": "video/mp4"},
            content=b"MZ\x90\x00" + b"\x00" * 2048,
        )
        self.assertEqual(r_exe.status_code, 400)
        r_pdf = self.client.post(
            "/jobs/upload?filename=doc.mp4&mode=ad",
            headers={**h, "Content-Type": "application/octet-stream"},
            content=b"%PDF-1.7\n" + b"0" * 2048,
        )
        self.assertEqual(r_pdf.status_code, 400)
        # Ningún archivo temporal abandonado
        self.assertEqual(before_dirs, set(server.JOBS_WORK_ROOT.glob("upload_*")))

        # 6d. Archivo multimedia MP4 válido -> 200
        with mock.patch.object(server._EXECUTOR, "submit"):
            r_ok = self.client.post(
                "/jobs/upload?filename=valido.mp4&mode=ad",
                headers={**h, "Content-Type": "video/mp4"},
                content=VALID_MP4_BYTES,
            )
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        shutil.rmtree(server.JOBS_WORK_ROOT / f"upload_{r_ok.json()['job_id']}", ignore_errors=True)

    # 7. Protección de API keys en URL y sanitización
    def test_07_api_key_protection(self) -> None:
        h = self._register_client()
        r = self.client.post(
            "/jobs/upload?filename=ok.mp4&mode=ad&gemini_api_key=AIzaSyDummyKey123456789012345",
            headers=h,
            content=VALID_MP4_BYTES,
        )
        self.assertEqual(r.status_code, 400)
        sanitized = server._sanitize_error_text("AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz123 en /app/work/x.mp4")
        self.assertNotIn("AIzaSy", sanitized)
        self.assertNotIn("/app/work", sanitized)

    # 8. Cancelación real de subproceso activo y limpieza de temporales
    def test_08_cancel_active_subprocess_and_cleanup(self) -> None:
        h = self._register_client()
        job_id = "activecancel2"
        up_dir = server.JOBS_WORK_ROOT / f"upload_{job_id}"
        up_dir.mkdir(parents=True, exist_ok=True)
        (up_dir / "temp.mp4").write_bytes(VALID_MP4_BYTES)

        server._JOBS[job_id] = {
            "job_id": job_id,
            "owner_id": h["X-Client-Id"],
            "video_id": "local_temp_123456789012",
            "mode": "ad",
            "source_type": "local",
            "status": "processing",
            "cached": False,
            "progress_percent": 30,
            "progress_message": "Procesando...",
            "live_summary": "",
            "created_at": time.time(),
        }
        server._UPLOAD_DIRS[job_id] = up_dir
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        server._ACTIVE_PROCS[job_id] = proc
        try:
            r = self.client.post(f"/jobs/{job_id}/cancel", headers=h)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["status"], "cancelled")
            self.assertIsNotNone(proc.poll())
            self.assertFalse(up_dir.exists())
            self.assertEqual(get_job_record(job_id)["status"], "cancelled")
        finally:
            if proc.poll() is None:
                proc.kill()

    # 9. Recuperación y concurrencia de cuotas + separación BYOK
    def test_09_quota_recovery_concurrency_and_byok(self) -> None:
        def _worker(_i: int) -> None:
            record_gemini_usage(1000, 500, 1500, model=DEFAULT_GEMINI_MODEL, scope="server")

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(_worker, range(8)))

        usage = get_daily_gemini_usage(scope="server")
        self.assertEqual(usage["requests"], 8)
        self.assertEqual(usage["total_tokens"], 12_000)

        with self.assertRaises(GeminiQuotaLimitError):
            check_gemini_quota_before_call(scope="server", max_tokens_override=10_000)

        # BYOK separado
        check_gemini_quota_before_call(scope="byok:abc123def456", max_tokens_override=50_000)

    # 10. Modelos Gemini, manifest sin rutas absolutas y clasificación de errores
    def test_10_models_manifest_and_errors(self) -> None:
        self.assertEqual(resolve_gemini_model("gemini-2.5-flash-lite"), "gemini-3.5-flash-lite")
        self.assertEqual(resolve_gemini_model("gemini-3.5-flash-lite"), "gemini-3.5-flash-lite")
        cands = get_gemini_model_candidates()
        self.assertEqual(cands[0], "gemini-3.5-flash-lite")
        self.assertIn("gemini-3.5-flash", cands)
        self.assertIn("gemini-2.5-flash", cands)
        demo = EpisodeScript(
            summary="Prueba",
            segments=[
                Segment(start_sec=0.0, end_sec=2.0, type="ad", speaker_id="AD", character_name="Narrador", text="Escena.", voice_profile="narrator_ad")
            ],
        )
        m_path = export_overlay_package(
            _TEST_TMP / "pkg_m",
            raw_input=r"C:\server\secret\file.mp4",
            title="file",
            duration_sec=5.0,
            mode="ad",
            script=demo,
            voice_wavs={},
            clips_by_track={},
            source_url_override=r"C:\server\secret\file.mp4",
            video_id_override="local_file_123456789012",
        )
        m = json.loads(m_path.read_text(encoding="utf-8"))
        self.assertIsNone(m["source_url"])
        self.assertEqual(m["video_id"], "local_file_123456789012")
        self.assertEqual(classify_ytdlp_error("ERROR: Private video")[0], "video_restricted")

    # 11. bot_check detiene reintentos redundantes en download_from_url (solo 1 intento)
    def test_11_bot_check_stops_redundant_retries(self) -> None:
        cat, _, retryable = classify_ytdlp_error("ERROR: [youtube] jcG7KS7sPwl: Sign in to confirm you're not a bot")
        self.assertEqual((cat, retryable), ("bot_check", False))

        from src.media import download_from_url

        fake_proc = mock.MagicMock()
        fake_proc.returncode = 1
        fake_proc.stderr = "ERROR: [youtube] jcG7KS7sPwl: Sign in to confirm you're not a bot"
        fake_proc.stdout = ""
        with mock.patch("src.media.subprocess.run", return_value=fake_proc) as m_run:
            with self.assertRaises(RuntimeError) as ctx:
                download_from_url("https://www.youtube.com/watch?v=jcG7KS7sPwl", _TEST_TMP / "bot_test")
            self.assertIn("[yt-dlp:bot_check]", str(ctx.exception))
            self.assertEqual(m_run.call_count, 1)

    # 12. Upload local: archivo pequeño, archivo grande chunked (sin Content-Length) y rechazo anticipado 413
    def test_12_upload_small_large_known_and_chunked_content_length(self) -> None:
        hdrs = self._register_client()

        small_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 4096
        with mock.patch.object(server._EXECUTOR, "submit", return_value=mock.MagicMock()):
            r_small = self.client.post(
                "/jobs/upload?filename=clip_small.mp4&mode=ad",
                headers={**hdrs, "Content-Type": "application/octet-stream"},
                content=small_mp4,
            )
            self.assertEqual(r_small.status_code, 200, r_small.text)
            self.assertEqual(r_small.json()["status"], "queued")

            def _chunked_mp4():
                yield b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
                block = b"\x00" * (256 * 1024)
                for _ in range(8):
                    yield block

            r_chunked = self.client.post(
                "/jobs/upload?filename=clip_chunked.mp4&mode=both",
                headers={**hdrs, "Content-Type": "application/octet-stream"},
                content=_chunked_mp4(),
            )
            self.assertEqual(r_chunked.status_code, 200, r_chunked.text)
            self.assertEqual(r_chunked.json()["status"], "queued")
            self.assertNotEqual(r_small.json()["job_id"], r_chunked.json()["job_id"])

            with mock.patch.dict(os.environ, {"SONORA_MAX_UPLOAD_MB": "1"}):
                r_big = self.client.post(
                    "/jobs/upload?filename=too_big.mp4&mode=ad",
                    headers={
                        **hdrs,
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(5 * 1024 * 1024),
                    },
                    content=small_mp4,
                )
                self.assertEqual(r_big.status_code, 413)


if __name__ == "__main__":
    unittest.main(verbosity=2)
