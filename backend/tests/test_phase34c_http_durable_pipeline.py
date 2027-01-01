"""Pruebas de integración HTTP end-to-end de Fase 3.4C:
Valida el flujo real POST /jobs/upload -> _run_overlay_job -> execute_durable_local_pipeline ->
analyze_video_chunked (con checkpoints) -> export_overlay_package -> GET /jobs/{id} -> GET /tracks/youtube/{vid},
utilizando TestClient real, LocalSimulatedObjectStorage y Gemini simulado (0 llamadas externas).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import server
from src import state_store
from src.analyzer import Segment
from src.checkpoint_manager import BlockSpec, GeminiCheckpointManager, LeaseLostError
from src.durable_storage import (
    DurableJobState,
    DurableJobStore,
    LocalSimulatedObjectStorage,
)
from src.title_identification import (
    GroundingProvider,
    GroundingQueryResult,
    GroundingSource,
    HomologousTitleIdentifier,
    IdentificationStatus,
    LocalFilenameHints,
)

VALID_MP4_HEADER = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"


def _make_valid_mp4(tag: bytes = b"A", size: int = 8192) -> bytes:
    pad = (tag * ((size // max(1, len(tag))) + 1))[: max(0, size - len(VALID_MP4_HEADER))]
    return VALID_MP4_HEADER + pad


class _SimGrounding(GroundingProvider):
    def __init__(self, responder) -> None:
        self._responder = responder
        self.calls = 0

    def supports_grounding(self) -> bool:
        return True

    def identify_with_grounding(
        self,
        *,
        hints: LocalFilenameHints,
        extra_context_text: str = "",
        duration_sec: float | None = None,
    ) -> GroundingQueryResult:
        self.calls += 1
        return self._responder(hints, extra_context_text, duration_sec)


class Phase34CHttpDurablePipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="sonorad_p34c_"))
        self.db_path = self._tmp / "state.db"
        self.durable_root = self._tmp / "durable_store"
        self.cache_root = self._tmp / "cache_overlays"
        self.jobs_work_root = self._tmp / "work_jobs"
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self.jobs_work_root.mkdir(parents=True, exist_ok=True)

        self._orig_env_db = os.environ.get("SONORA_STATE_DB")
        os.environ["SONORA_STATE_DB"] = str(self.db_path)
        state_store._INITIALIZED_DBS.clear()

        self._orig_cache_root = server.CACHE_ROOT
        self._orig_jobs_work_root = server.JOBS_WORK_ROOT
        self._orig_storage = server._DURABLE_STORAGE
        self._orig_store = server._DURABLE_JOB_STORE
        self._orig_cm = server._CHECKPOINT_MANAGER
        self._orig_ti = server._TITLE_IDENTIFIER
        self._orig_exec = server._LOCAL_CHUNK_EXECUTOR_OVERRIDE
        self._orig_dur = server._LOCAL_DURATION_OVERRIDE
        self._orig_events = server._LOCAL_EVENTS_SINK

        server.CACHE_ROOT = self.cache_root
        server.JOBS_WORK_ROOT = self.jobs_work_root
        self._rebuild_durable_instances(grounding_provider=None)
        server._LOCAL_EVENTS_SINK = []
        self._clear_volatile_ram()
        self.client = TestClient(server.app)

    def tearDown(self) -> None:
        self._clear_volatile_ram()
        server.CACHE_ROOT = self._orig_cache_root
        server.JOBS_WORK_ROOT = self._orig_jobs_work_root
        server._DURABLE_STORAGE = self._orig_storage
        server._DURABLE_JOB_STORE = self._orig_store
        server._CHECKPOINT_MANAGER = self._orig_cm
        server._TITLE_IDENTIFIER = self._orig_ti
        server._LOCAL_CHUNK_EXECUTOR_OVERRIDE = self._orig_exec
        server._LOCAL_DURATION_OVERRIDE = self._orig_dur
        server._LOCAL_EVENTS_SINK = self._orig_events
        if self._orig_env_db is None:
            os.environ.pop("SONORA_STATE_DB", None)
        else:
            os.environ["SONORA_STATE_DB"] = self._orig_env_db
        state_store._INITIALIZED_DBS.clear()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _clear_volatile_ram(self) -> None:
        with server._JOBS_LOCK:
            server._JOBS.clear()
            server._CANCELLED_JOBS.clear()
            server._ACTIVE_PROCS.clear()
            server._UPLOAD_DIRS.clear()
            server._ENQUEUED_DURABLE_JOBS.clear()
        with server._RATE_LOCK:
            server._RATE_BUCKETS.clear()

    def _rebuild_durable_instances(
        self,
        *,
        grounding_provider: GroundingProvider | None = None,
        job_lease_ttl_sec: float = 300.0,
    ) -> None:
        st = LocalSimulatedObjectStorage(self.durable_root)
        js = DurableJobStore(st)
        cm = GeminiCheckpointManager(st, js, job_lease_ttl_sec=job_lease_ttl_sec)
        ti = HomologousTitleIdentifier(st, grounding_provider=grounding_provider)
        server._DURABLE_STORAGE = st
        server._DURABLE_JOB_STORE = js
        server._CHECKPOINT_MANAGER = cm
        server._TITLE_IDENTIFIER = ti

    def _register_client(self) -> tuple[dict[str, str], str]:
        r = self.client.post("/auth/register")
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        headers = {
            "X-Client-Id": data["client_id"],
            "Authorization": f"Bearer {data['client_secret']}",
        }
        return headers, data["client_id"]

    def _wait_for_job_terminal(self, job_id: str, headers: dict[str, str], timeout_sec: float = 8.0) -> dict:
        deadline = time.time() + timeout_sec
        last = {}
        while time.time() < deadline:
            resp = self.client.get(f"/jobs/{job_id}", headers=headers)
            self.assertEqual(resp.status_code, 200, resp.text)
            last = resp.json()
            if last["status"] in ("completed", "failed", "cancelled"):
                return last
            time.sleep(0.05)
        return last

    # A. Flujo normal HTTP end-to-end (POST /jobs/upload -> durable -> checkpoints -> manifest -> GET /jobs -> GET /tracks)
    def test_A_http_upload_runs_durable_pipeline_checkpoints_and_manifest_with_identification(self) -> None:
        grounding = _SimGrounding(
            lambda h, c, d: GroundingQueryResult(
                grounding_available=True,
                raw_json={
                    "canonical_title": "El viaje de Chihiro",
                    "original_title": "Sen to Chihiro no Kamikakushi",
                    "localized_title": "El viaje de Chihiro",
                    "release_year": 2001,
                    "media_type": "movie",
                    "confidence": 0.95,
                },
                sources=[GroundingSource(url="https://www.themoviedb.org/movie/129", title="TMDB", domain="www.themoviedb.org")],
            )
        )
        self._rebuild_durable_instances(grounding_provider=grounding)
        headers, _ = self._register_client()

        executed_tags: list[str] = []

        def fake_gemini_chunk(**kwargs):
            tag = kwargs["chunk_tag"]
            offset = kwargs["offset"]
            executed_tags.append(tag)
            return (
                [
                    Segment(
                        type="ad",
                        start_sec=offset + 2.0,
                        end_sec=offset + 5.0,
                        speaker_id="AD",
                        character_name="Narrador AD",
                        voice_profile="narrator_ad",
                        text=f"Escena verificada del bloque {tag}.",
                    )
                ],
                [f"Resumen bloque {tag}."],
            )

        server._LOCAL_CHUNK_EXECUTOR_OVERRIDE = fake_gemini_chunk
        server._LOCAL_DURATION_OVERRIDE = 650.0  # 3 bloques dinámicos (0-245, 240-485, 480-650)

        mp4_data = _make_valid_mp4(b"CHIHIRO_PROXY")
        r_up = self.client.post(
            "/jobs/upload?filename=Chihiro_2001_proxy_480p.mp4&mode=both",
            headers={**headers, "Content-Type": "video/mp4"},
            content=mp4_data,
        )
        self.assertEqual(r_up.status_code, 200, r_up.text)
        up_data = r_up.json()
        job_id = up_data["job_id"]
        video_id = up_data["video_id"]

        final_status = self._wait_for_job_terminal(job_id, headers)
        self.assertEqual(final_status["status"], "completed", final_status)
        self.assertEqual(final_status["progress_percent"], 100)
        self.assertEqual(len(executed_tags), 3)

        # Verificar registro durable, checkpoints y manifest
        rec = server._DURABLE_JOB_STORE.get_job(job_id)
        self.assertIsNotNone(rec)
        self.assertEqual(rec.state, DurableJobState.COMPLETED)
        self.assertEqual(rec.original_filename, "Chihiro_2001.mp4")
        self.assertEqual(rec.proxy_sha256, hashlib.sha256(mp4_data).hexdigest())
        self.assertEqual(rec.completed_blocks, 3)

        r_track = self.client.get(f"/tracks/youtube/{video_id}", headers=headers)
        self.assertEqual(r_track.status_code, 200, r_track.text)
        manifest = r_track.json()["manifest"]
        self.assertEqual(manifest["video_id"], video_id)
        self.assertEqual(manifest["title"], "El viaje de Chihiro")
        self.assertEqual(manifest["identification"]["identification_status"], "VERIFIED")
        self.assertEqual(manifest["identification"]["original_filename"], "Chihiro_2001.mp4")
        self.assertGreaterEqual(len(manifest["segments"]), 3)

    # B. Interrupción real del worker HTTP -> reinicio completo -> startup recovery -> NO repite bloque 1
    def test_B_http_interruption_restart_and_startup_recovery_reuses_completed_blocks(self) -> None:
        headers, _ = self._register_client()
        run1_tags: list[str] = []

        def fail_on_block_2(**kwargs):
            tag = kwargs["chunk_tag"]
            offset = kwargs["offset"]
            run1_tags.append(tag)
            if tag == "02":
                raise RuntimeError("Fallo simulado en bloque 2 tras completar bloque 1")
            return (
                [
                    Segment(
                        type="ad",
                        start_sec=offset + 2.0,
                        end_sec=offset + 5.0,
                        speaker_id="AD",
                        character_name="Narrador AD",
                        voice_profile="narrator_ad",
                        text=f"Narración bloque {tag}.",
                    )
                ],
                [f"Resumen {tag}."],
            )

        server._LOCAL_CHUNK_EXECUTOR_OVERRIDE = fail_on_block_2
        server._LOCAL_DURATION_OVERRIDE = 650.0

        r_up = self.client.post(
            "/jobs/upload?filename=Interrupcion_proxy_480p.mp4&mode=ad",
            headers={**headers, "Content-Type": "video/mp4"},
            content=_make_valid_mp4(b"INTERRUPT_TEST"),
        )
        self.assertEqual(r_up.status_code, 200, r_up.text)
        job_id = r_up.json()["job_id"]
        video_id = r_up.json()["video_id"]

        # Esperar a que el worker falle en el bloque 2 (sin polling infinito!)
        status1 = self._wait_for_job_terminal(job_id, headers)
        self.assertEqual(status1["status"], "failed")
        self.assertEqual(status1.get("durable_state"), "RECOVERABLE")
        self.assertEqual(run1_tags, ["01", "02"])

        # Simular reinicio completo: limpiar RAM, temporales y recrear instancias durable
        self._clear_volatile_ram()
        shutil.rmtree(self.jobs_work_root, ignore_errors=True)
        self.jobs_work_root.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(self.cache_root, ignore_errors=True)
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self._rebuild_durable_instances(grounding_provider=None)

        run2_tags: list[str] = []

        def succeed_remaining(**kwargs):
            tag = kwargs["chunk_tag"]
            offset = kwargs["offset"]
            run2_tags.append(tag)
            return (
                [
                    Segment(
                        type="ad",
                        start_sec=offset + 2.0,
                        end_sec=offset + 5.0,
                        speaker_id="AD",
                        character_name="Narrador AD",
                        voice_profile="narrator_ad",
                        text=f"Narración recuperada bloque {tag}.",
                    )
                ],
                [f"Resumen {tag}."],
            )

        server._LOCAL_CHUNK_EXECUTOR_OVERRIDE = succeed_remaining
        rec_summary = server.recover_and_enqueue_durable_jobs(enqueue=True)
        self.assertIn(job_id, rec_summary["enqueued"])

        # Idempotencia: segunda llamada a startup recovery NO debe reencolar duplicado
        rec_summary_2 = server.recover_and_enqueue_durable_jobs(enqueue=True)
        self.assertNotIn(job_id, rec_summary_2["enqueued"])

        status2 = self._wait_for_job_terminal(job_id, headers)
        self.assertEqual(status2["status"], "completed", status2)
        self.assertNotIn("01", run2_tags, "Bloque 01 ya completado NO debe reprocesarse tras reinicio")
        self.assertIn("02", run2_tags)

        r_track = self.client.get(f"/tracks/youtube/{video_id}", headers=headers)
        self.assertEqual(r_track.status_code, 200, r_track.text)
        self.assertEqual(r_track.json()["manifest"]["video_id"], video_id)

    # C. Autorización tras pérdida de SQLite (package_owners recuperado desde almacenamiento durable)
    def test_C_authorization_survives_sqlite_package_owners_loss_and_blocks_other_users(self) -> None:
        owner_h, owner_id = self._register_client()
        other_h, _ = self._register_client()

        server._LOCAL_CHUNK_EXECUTOR_OVERRIDE = lambda **kw: (
            [Segment(type="ad", start_sec=1.0, end_sec=3.0, speaker_id="AD", character_name="Narrador AD", voice_profile="narrator_ad", text="Ok.")],
            ["Sum."],
        )
        server._LOCAL_DURATION_OVERRIDE = 100.0

        r_up = self.client.post(
            "/jobs/upload?filename=Privado.mp4&mode=ad",
            headers={**owner_h, "Content-Type": "video/mp4"},
            content=_make_valid_mp4(b"AUTH_PRIVATE"),
        )
        self.assertEqual(r_up.status_code, 200)
        job_id = r_up.json()["job_id"]
        video_id = r_up.json()["video_id"]
        self.assertEqual(self._wait_for_job_terminal(job_id, owner_h)["status"], "completed")

        # Borrar tabla package_owners y caché de disco para simular pérdida de estado efímero
        conn = state_store._connect()
        try:
            conn.execute("DELETE FROM package_owners")
        finally:
            conn.close()
        shutil.rmtree(self.cache_root / video_id, ignore_errors=True)
        self.assertIsNone(state_store.get_package_owner(video_id))

        # Dueño legítimo recupera acceso (200) y manifest desde almacenamiento durable
        self.assertEqual(self.client.get(f"/tracks/youtube/{video_id}", headers=owner_h).status_code, 200)
        # Otro usuario sigue bloqueado (403)
        self.assertEqual(self.client.get(f"/tracks/youtube/{video_id}", headers=other_h).status_code, 403)
        # Anónimo sigue bloqueado (401)
        self.assertEqual(self.client.get(f"/tracks/youtube/{video_id}").status_code, 401)

    # D. Proxy: fallo de almacenamiento rechaza upload (503) sin encolar; cleanup no borra RECOVERABLE; proxy ausente/alterado -> FAILED
    def test_D_proxy_mandatory_persistence_error_rejects_upload_and_cleanup_protects_recoverable(self) -> None:
        headers, _ = self._register_client()

        # Simular fallo de escritura en almacenamiento durable -> debe rechazar con 503 y NO encolar
        with mock.patch.object(server._DURABLE_JOB_STORE, "save_proxy_from_file", side_effect=OSError("Disco durable lleno")), \
             mock.patch.object(server._EXECUTOR, "submit") as m_submit:
            r_fail = self.client.post(
                "/jobs/upload?filename=fallo_store.mp4&mode=ad",
                headers={**headers, "Content-Type": "video/mp4"},
                content=_make_valid_mp4(b"FAIL_STORE"),
            )
            self.assertEqual(r_fail.status_code, 503)
            self.assertEqual(m_submit.call_count, 0)
            self.assertEqual(list(self.jobs_work_root.glob("upload_*")), [])

        # cleanup_expired_jobs NO debe borrar trabajos RECOVERABLE
        rec_r, _ = server._DURABLE_JOB_STORE.create_or_get_job(
            job_id="job_rec_keep", work_id="local_keep", owner_id="u1", ttl_sec=1.0
        )
        server._DURABLE_JOB_STORE.save_proxy(rec_r.job_id, b"KEEP_PROXY")
        server._DURABLE_JOB_STORE.transition_state(rec_r.job_id, DurableJobState.RECOVERABLE)
        cleaned = server._DURABLE_JOB_STORE.cleanup_expired_jobs(now_ts=time.time() + 9999.0)
        self.assertNotIn("job_rec_keep", cleaned)
        self.assertTrue(server._DURABLE_STORAGE.exists(server._DURABLE_JOB_STORE.get_job("job_rec_keep").proxy_key))

        # Startup con proxy alterado -> FAILED explícito (no se encola)
        rec_bad, _ = server._DURABLE_JOB_STORE.create_or_get_job(job_id="job_bad_sha", work_id="local_bad", owner_id="u1")
        pkey, _ = server._DURABLE_JOB_STORE.save_proxy(rec_bad.job_id, b"GOOD_BYTES")
        server._DURABLE_STORAGE.put_bytes(pkey, b"TAMPERED_BYTES")
        summary = server.recover_and_enqueue_durable_jobs(enqueue=False)
        self.assertIn("job_bad_sha", summary["marked_failed"])
        self.assertEqual(server._DURABLE_JOB_STORE.get_job("job_bad_sha").state, DurableJobState.FAILED)

    # E. Checkpoints: fingerprint vacío o distinto debe rechazarse estrictamente
    def test_E_checkpoint_rejects_empty_and_mismatched_params_fingerprint(self) -> None:
        st = server._DURABLE_STORAGE
        js = server._DURABLE_JOB_STORE
        cm = server._CHECKPOINT_MANAGER

        rec, _ = js.create_or_get_job(job_id="job_fp_test", work_id="local_fp", owner_id="u1")
        _, sha = js.save_proxy(rec.job_id, b"FP_PROXY_DATA")
        spec = BlockSpec(block_index=0, start_sec=0.0, end_sec=120.0)
        cm.commit_block_result(
            job=js.get_job(rec.job_id),
            spec=spec,
            model_used="gemini-3.5-flash-lite",
            result_json={"segments": [{"type": "ad", "start_sec": 1.0, "end_sec": 2.0, "text": "Hola."}]},
            params_fingerprint="",  # Fingerprint vacío
        )
        events: list[dict] = []
        valid = cm.load_valid_completed_blocks(
            rec.job_id,
            sha,
            expected_params_fingerprint="m=both|ext=0|fps=1|gen=1",
            events_sink=events,
        )
        self.assertEqual(valid, {}, "Checkpoint con params_fingerprint vacío debe rechazarse cuando se espera fingerprint")
        self.assertTrue(any(e.get("reason") == "params_fingerprint_missing" for e in events))

    # F. Concurrencia, leases con TTL expirado, worker obsoleto bloqueado, dedup HTTP y cancelación coherente
    def test_F_leases_ttl_reclaim_stale_worker_blocked_dedup_and_coherent_cancel(self) -> None:
        # 1. Lease abandonado con TTL corto es reclamado por worker nuevo; worker viejo recibe LeaseLostError
        self._rebuild_durable_instances(job_lease_ttl_sec=0.1)
        st = server._DURABLE_STORAGE
        js = server._DURABLE_JOB_STORE
        cm = server._CHECKPOINT_MANAGER

        rec, _ = js.create_or_get_job(job_id="job_lease_ttl", work_id="local_lease", owner_id="u1")
        js.save_proxy(rec.job_id, b"LEASE_PROXY")
        self.assertTrue(cm.acquire_job_lease(rec.job_id, "worker-old", ttl_sec=0.08))
        self.assertFalse(cm.acquire_job_lease(rec.job_id, "worker-new", ttl_sec=5.0))
        time.sleep(0.12)
        self.assertTrue(cm.acquire_job_lease(rec.job_id, "worker-new", ttl_sec=5.0))

        with self.assertRaises(LeaseLostError):
            cm.commit_block_result(
                job=js.get_job(rec.job_id),
                spec=BlockSpec(block_index=0, start_sec=0.0, end_sec=60.0),
                model_used="gemini-3.5-flash-lite",
                result_json={"segments": [{"type": "ad", "start_sec": 1.0, "end_sec": 2.0, "text": "Stale."}]},
                params_fingerprint="m=both|ext=0|fps=1|gen=1",
                worker_id="worker-old",
                require_job_lease=True,
            )
        cm.release_job_lease(rec.job_id, "worker-new")

        # 2. Deduplicación HTTP de dos subidas idénticas del mismo cliente
        headers, _ = self._register_client()
        same_mp4 = _make_valid_mp4(b"SAME_CONTENT_DEDUP")
        with mock.patch.object(server._EXECUTOR, "submit") as m_sub:
            r1 = self.client.post(
                "/jobs/upload?filename=dedup.mp4&mode=ad",
                headers={**headers, "Content-Type": "video/mp4"},
                content=same_mp4,
            )
            r2 = self.client.post(
                "/jobs/upload?filename=dedup.mp4&mode=ad",
                headers={**headers, "Content-Type": "video/mp4"},
                content=same_mp4,
            )
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r1.json()["job_id"], r2.json()["job_id"])
            self.assertEqual(m_sub.call_count, 1)

        # 3. Cancelación coherente actualiza estado durable a CANCELLED y startup NO lo reanuda
        jid = r1.json()["job_id"]
        r_can = self.client.post(f"/jobs/{jid}/cancel", headers=headers)
        self.assertEqual(r_can.status_code, 200)
        self.assertEqual(r_can.json()["status"], "cancelled")
        self.assertEqual(server._DURABLE_JOB_STORE.get_job(jid).state, DurableJobState.CANCELLED)
        rec_after_cancel = server.recover_and_enqueue_durable_jobs(enqueue=False)
        self.assertNotIn(jid, rec_after_cancel["enqueued"])
        self.assertIn(jid, rec_after_cancel["skipped"])

    # H. Registro durable corrupto -> HTTP 500 con diagnóstico claro (diferenciado de 404)
    def test_H_corrupt_durable_job_returns_500_distinct_from_404(self) -> None:
        headers, _ = self._register_client()
        self.assertEqual(self.client.get("/jobs/nonexistent_id", headers=headers).status_code, 404)

        server._DURABLE_STORAGE.put_bytes(
            server._DURABLE_JOB_STORE.job_state_key("job_corrupt_http"),
            b"{invalid_json",
            "application/json",
        )
        r_cor = self.client.get("/jobs/job_corrupt_http", headers=headers)
        self.assertEqual(r_cor.status_code, 500)
        self.assertIn("corrupto", r_cor.json()["detail"].lower())


if __name__ == "__main__":
    unittest.main()
