"""Pruebas de regresión de Fase 3.4E (D01, D02, D04, D05, D06, D09):
- D01: Aislamiento de errores por trabajo en startup y manejo seguro de COMPLETED sin manifest / corrupto.
- D02: Aislamiento BYOK concurrente sin mutación global de os.environ['GEMINI_API_KEY'].
- D04: Ciclo de vida FastAPI lifespan con TestClient como context manager (recuperación automática).
- D05: Reintento HTTP sobre trabajo RECOVERABLE inactivo (mismo job_id, sin reproceso, concurrencia segura).
- D06: Deduplicación por configuración real (incluyendo extended_ad y retrocompatibilidad con registros antiguos).
- D09: Cancelación durante bloque en ejecución conservando checkpoints previos y proxy durable.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import server
from src import state_store
from src.analyzer import Segment
from src.checkpoint_manager import BlockSpec, GeminiCheckpointManager
from src.durable_storage import (
    DurableJobState,
    DurableJobStore,
    LocalSimulatedObjectStorage,
)
from src.title_identification import HomologousTitleIdentifier

VALID_MP4_HEADER = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"


def _make_valid_mp4(tag: bytes = b"E", size: int = 8192) -> bytes:
    pad = (tag * ((size // max(1, len(tag))) + 1))[: max(0, size - len(VALID_MP4_HEADER))]
    return VALID_MP4_HEADER + pad


class Phase34ERobustnessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="sonorad_p34e_"))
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
        self._rebuild_durable_instances()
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
        with server._STARTUP_LOCK:
            server._STARTUP_COMPLETED = False

    def _rebuild_durable_instances(self) -> None:
        st = LocalSimulatedObjectStorage(self.durable_root)
        js = DurableJobStore(st)
        cm = GeminiCheckpointManager(st, js)
        ti = HomologousTitleIdentifier(st, grounding_provider=None)
        server._DURABLE_STORAGE = st
        server._DURABLE_JOB_STORE = js
        server._CHECKPOINT_MANAGER = cm
        server._TITLE_IDENTIFIER = ti

    def _register_client(self) -> tuple[dict[str, str], str]:
        r = self.client.post("/auth/register")
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        return {
            "X-Client-Id": data["client_id"],
            "Authorization": f"Bearer {data['client_secret']}",
        }, data["client_id"]

    def _wait_terminal(self, job_id: str, headers: dict[str, str], timeout_sec: float = 8.0) -> dict:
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

    # TEST 1 (D01): Aislamiento de errores en startup + COMPLETED sin manifest / corrupto + esquema incompatible + idempotencia
    def test_01_d01_startup_isolates_corrupt_and_inconsistent_completed_jobs(self) -> None:
        st = server._DURABLE_STORAGE
        js = server._DURABLE_JOB_STORE
        cm = server._CHECKPOINT_MANAGER

        # 1. COMPLETED con manifest válido
        r_ok, _ = js.create_or_get_job(job_id="01_completed_ok", work_id="local_ok", owner_id="u1")
        js.save_proxy(r_ok.job_id, b"PROXY_OK")
        m_key = js.manifest_object_key(r_ok.work_id)
        st.put_json(m_key, {"video_id": r_ok.work_id, "segments": []})
        js.transition_state(r_ok.job_id, DurableJobState.COMPLETED, manifest_key=m_key)

        # 2. COMPLETED sin manifest (inconsistente; debe preservar checkpoints sin lanzar OptimisticLockError)
        r_no_m, _ = js.create_or_get_job(job_id="02_completed_no_manifest", work_id="local_nom", owner_id="u1")
        js.save_proxy(r_no_m.job_id, b"PROXY_NOM")
        cm.commit_block_result(
            job=js.get_job(r_no_m.job_id),
            spec=BlockSpec(block_index=0, start_sec=0.0, end_sec=120.0),
            model_used="gemini-3.5-flash-lite",
            result_json={"segments": [{"type": "ad", "start_sec": 1.0, "end_sec": 2.0, "text": "Guardado."}]},
            params_fingerprint="m=both|ext=0|fps=1|gen=1",
        )
        js.transition_state(r_no_m.job_id, DurableJobState.COMPLETED, manifest_key="manifests/local_nom/manifest.json")

        # 3. COMPLETED con manifest corrupto
        r_cor_m, _ = js.create_or_get_job(job_id="03_completed_corrupt_manifest", work_id="local_corm", owner_id="u1")
        js.save_proxy(r_cor_m.job_id, b"PROXY_CORM")
        cor_m_key = js.manifest_object_key(r_cor_m.work_id)
        st.put_bytes(cor_m_key, b"{broken_manifest", "application/json")
        js.transition_state(r_cor_m.job_id, DurableJobState.COMPLETED, manifest_key=cor_m_key)

        # 4. Registro JSON corrupto
        st.put_bytes(js.job_state_key("04_corrupt_json"), b"{bad_json", "application/json")

        # 5. Registro con esquema incompatible
        st.put_json(js.job_state_key("05_bad_schema"), {"job_id": "05_bad_schema", "schema_version": 99})

        # 6. Registro RECOVERABLE válido DESPUÉS de todos los defectuosos (debe recuperarse!)
        r_rec, _ = js.create_or_get_job(job_id="06_recoverable_healthy", work_id="local_rec_ok", owner_id="u1")
        js.save_proxy(r_rec.job_id, b"PROXY_HEALTHY")
        js.transition_state(r_rec.job_id, DurableJobState.RECOVERABLE)

        with mock.patch.object(server._EXECUTOR, "submit") as m_sub:
            summary1 = server.recover_and_enqueue_durable_jobs(enqueue=True)
            summary2 = server.recover_and_enqueue_durable_jobs(enqueue=True)

        self.assertEqual(summary1["examined"], 6)
        self.assertIn("01_completed_ok", summary1["completed_skipped"])
        self.assertIn("02_completed_no_manifest", summary1["inconsistent"])
        self.assertIn("03_completed_corrupt_manifest", summary1["inconsistent"])
        self.assertIn("04_corrupt_json", summary1["corrupt"])
        self.assertIn("05_bad_schema", summary1["corrupt"])
        self.assertEqual(summary1["enqueued"], ["06_recoverable_healthy"])
        # Idempotencia: segunda ejecución no vuelve a encolar
        self.assertEqual(summary2["enqueued"], [])
        self.assertEqual(m_sub.call_count, 1)
        # Checkpoints del trabajo inconsistente se conservaron intactos
        self.assertEqual(len(cm.load_valid_completed_blocks("02_completed_no_manifest", js.get_job("02_completed_no_manifest").proxy_sha256, "m=both|ext=0|fps=1|gen=1")), 1)

    # TEST 2 & 4 (D05): Reintento HTTP sobre RECOVERABLE inactivo (mismo job_id, sin reproceso, concurrencia y casos proxy)
    def test_02_d05_http_retry_requeues_recoverable_same_job_id_without_reprocessing_and_handles_concurrency(self) -> None:
        headers, _ = self._register_client()
        mp4_data = _make_valid_mp4(b"D05_RETRY_VIDEO")

        run1_tags: list[str] = []

        def fail_block_2(**kwargs):
            tag = kwargs["chunk_tag"]
            offset = kwargs["offset"]
            run1_tags.append(tag)
            if tag == "02":
                raise RuntimeError("Corte temporal en bloque 2")
            return (
                [Segment(type="ad", start_sec=offset + 2.0, end_sec=offset + 5.0, speaker_id="AD", character_name="Narrador AD", voice_profile="narrator_ad", text=f"Bloque {tag}.")],
                [f"Resumen {tag}."],
            )

        server._LOCAL_CHUNK_EXECUTOR_OVERRIDE = fail_block_2
        server._LOCAL_DURATION_OVERRIDE = 650.0  # 3 bloques

        r1 = self.client.post(
            "/jobs/upload?filename=retry_test.mp4&mode=ad",
            headers={**headers, "Content-Type": "video/mp4"},
            content=mp4_data,
        )
        self.assertEqual(r1.status_code, 200, r1.text)
        job_id = r1.json()["job_id"]
        st1 = self._wait_terminal(job_id, headers)
        self.assertEqual(st1["status"], "failed")
        self.assertEqual(st1.get("durable_state"), "RECOVERABLE")
        self.assertEqual(run1_tags, ["01", "02"])

        # Reintento HTTP concurrente con dos solicitudes simultáneas del mismo video
        run2_tags: list[str] = []
        run2_lock = threading.Lock()

        def succeed_remaining(**kwargs):
            time.sleep(0.06)
            tag = kwargs["chunk_tag"]
            offset = kwargs["offset"]
            with run2_lock:
                run2_tags.append(tag)
            return (
                [Segment(type="ad", start_sec=offset + 2.0, end_sec=offset + 5.0, speaker_id="AD", character_name="Narrador AD", voice_profile="narrator_ad", text=f"Recuperado {tag}.")],
                [f"Resumen {tag}."],
            )

        server._LOCAL_CHUNK_EXECUTOR_OVERRIDE = succeed_remaining

        def send_retry():
            return self.client.post(
                "/jobs/upload?filename=retry_test.mp4&mode=ad",
                headers={**headers, "Content-Type": "video/mp4"},
                content=mp4_data,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_a = pool.submit(send_retry)
            f_b = pool.submit(send_retry)
            res_a, res_b = f_a.result(), f_b.result()

        self.assertEqual(res_a.status_code, 200, res_a.text)
        self.assertEqual(res_b.status_code, 200, res_b.text)
        self.assertEqual(res_a.json()["job_id"], job_id)
        self.assertEqual(res_b.json()["job_id"], job_id)
        self.assertIn(res_a.json()["status"], ("queued", "processing", "completed"))

        st2 = self._wait_terminal(job_id, headers)
        self.assertEqual(st2["status"], "completed", st2)
        self.assertNotIn("01", run2_tags, "Bloque 01 ya guardado NO debe reprocesarse en reintento HTTP")
        self.assertEqual(sorted(run2_tags), ["02", "03"], "Cada bloque pendiente debe ejecutarse exactamente una vez")

        # Reintento sobre trabajo ya COMPLETED -> devuelve completed sin reprocesar
        r_done = self.client.post(
            "/jobs/upload?filename=retry_test.mp4&mode=ad",
            headers={**headers, "Content-Type": "video/mp4"},
            content=mp4_data,
        )
        self.assertEqual(r_done.status_code, 200)
        self.assertEqual(r_done.json()["job_id"], job_id)
        self.assertEqual(r_done.json()["status"], "completed")

    # TEST 2b (D05): Reintento HTTP con proxy ausente o SHA alterado -> HTTP 503 y marcado FAILED
    def test_02b_d05_http_retry_rejects_missing_or_tampered_proxy(self) -> None:
        headers, owner_id = self._register_client()
        mp4_data = _make_valid_mp4(b"D05_BAD_PROXY")
        import hashlib
        sha = hashlib.sha256(mp4_data).hexdigest()

        rec, _ = server._DURABLE_JOB_STORE.create_or_get_job(
            job_id="job_d05_missing",
            work_id="local_d05_m",
            owner_id=owner_id,
            mode="ad",
            proxy_sha256=sha,
            processing_params={"mode": "ad", "extended_ad": False, "general": True, "analysis_fps": 1.0},
        )
        pkey, _ = server._DURABLE_JOB_STORE.save_proxy(rec.job_id, mp4_data)
        server._DURABLE_JOB_STORE.transition_state(rec.job_id, DurableJobState.RECOVERABLE)
        # Corromper proxy durable
        server._DURABLE_STORAGE.put_bytes(pkey, b"CORRUPTED_PROXY")

        r_bad = self.client.post(
            "/jobs/upload?filename=bad_proxy.mp4&mode=ad",
            headers={**headers, "Content-Type": "video/mp4"},
            content=mp4_data,
        )
        self.assertEqual(r_bad.status_code, 503)
        self.assertEqual(server._DURABLE_JOB_STORE.get_job(rec.job_id).state, DurableJobState.FAILED)

    # TEST 3 (D09): Cancelación durante bloque en ejecución conserva bloque 1 y proxy durable, no confirma bloque 2
    def test_03_d09_cancel_during_active_block_preserves_prior_checkpoints_and_proxy(self) -> None:
        headers, _ = self._register_client()
        block2_entered = threading.Event()
        release_block2 = threading.Event()

        def slow_block_2(**kwargs):
            tag = kwargs["chunk_tag"]
            offset = kwargs["offset"]
            if tag == "02":
                block2_entered.set()
                release_block2.wait(timeout=3.0)
            return (
                [Segment(type="ad", start_sec=offset + 2.0, end_sec=offset + 5.0, speaker_id="AD", character_name="Narrador AD", voice_profile="narrator_ad", text=f"Bloque {tag}.")],
                [f"Resumen {tag}."],
            )

        server._LOCAL_CHUNK_EXECUTOR_OVERRIDE = slow_block_2
        server._LOCAL_DURATION_OVERRIDE = 650.0

        r_up = self.client.post(
            "/jobs/upload?filename=cancel_mid.mp4&mode=ad",
            headers={**headers, "Content-Type": "video/mp4"},
            content=_make_valid_mp4(b"CANCEL_MID_BLOCK"),
        )
        self.assertEqual(r_up.status_code, 200)
        job_id = r_up.json()["job_id"]

        self.assertTrue(block2_entered.wait(timeout=5.0), "Worker no llegó al bloque 2 a tiempo")
        r_can = self.client.post(f"/jobs/{job_id}/cancel", headers=headers)
        self.assertEqual(r_can.status_code, 200)
        self.assertEqual(r_can.json()["status"], "cancelled")
        release_block2.set()

        # Esperar a que termine limpiamente el worker
        time.sleep(0.3)
        rec = server._DURABLE_JOB_STORE.get_job(job_id)
        self.assertEqual(rec.state, DurableJobState.CANCELLED)
        self.assertTrue(server._DURABLE_STORAGE.exists(rec.proxy_key), "El proxy durable NO debe eliminarse al cancelar")
        cps = server._CHECKPOINT_MANAGER.load_valid_completed_blocks(
            job_id,
            rec.proxy_sha256,
            expected_params_fingerprint="m=ad|ext=0|fps=1|gen=1",
        )
        self.assertEqual(list(cps.keys()), [0], "Bloque 01 debe conservarse y bloque 02 NO debe confirmarse tras cancelar")

    # TEST 5 (D06): Deduplicación distingue extended_ad y es retrocompatible con registros antiguos
    def test_05_d06_deduplication_distinguishes_extended_ad_and_is_backwards_compatible(self) -> None:
        headers, owner_id = self._register_client()
        mp4_data = _make_valid_mp4(b"EXTENDED_AD_DEDUP")

        with mock.patch.object(server._EXECUTOR, "submit") as m_sub:
            r_norm = self.client.post(
                "/jobs/upload?filename=pelicula.mp4&mode=ad&extended_ad=false",
                headers={**headers, "Content-Type": "video/mp4"},
                content=mp4_data,
            )
            r_ext = self.client.post(
                "/jobs/upload?filename=pelicula.mp4&mode=ad&extended_ad=true",
                headers={**headers, "Content-Type": "video/mp4"},
                content=mp4_data,
            )
            r_ext_dup = self.client.post(
                "/jobs/upload?filename=pelicula.mp4&mode=ad&extended_ad=true",
                headers={**headers, "Content-Type": "video/mp4"},
                content=mp4_data,
            )

        self.assertEqual(r_norm.status_code, 200)
        self.assertEqual(r_ext.status_code, 200)
        self.assertEqual(r_ext_dup.status_code, 200)
        self.assertNotEqual(r_norm.json()["job_id"], r_ext.json()["job_id"], "extended_ad=true NO debe deduplicar contra extended_ad=false")
        self.assertEqual(r_ext.json()["job_id"], r_ext_dup.json()["job_id"], "Misma configuración SÍ debe deduplicar")
        self.assertEqual(m_sub.call_count, 2)

        # Retrocompatibilidad: registro antiguo sin extended_ad en processing_params
        old_rec, created_old = server._DURABLE_JOB_STORE.create_or_get_job(
            job_id="legacy_no_ext",
            work_id="local_legacy",
            owner_id=owner_id,
            mode="both",
            proxy_sha256="sha_legacy_123",
            processing_params={},  # sin extended_ad
        )
        self.assertTrue(created_old)
        same_norm, created_norm = server._DURABLE_JOB_STORE.create_or_get_job(
            job_id="new_norm_attempt",
            work_id="local_new_n",
            owner_id=owner_id,
            mode="both",
            proxy_sha256="sha_legacy_123",
            processing_params={"extended_ad": False, "general": True, "analysis_fps": 1.0},
        )
        self.assertFalse(created_norm)
        self.assertEqual(same_norm.job_id, old_rec.job_id)

        diff_ext, created_ext = server._DURABLE_JOB_STORE.create_or_get_job(
            job_id="new_ext_attempt",
            work_id="local_new_e",
            owner_id=owner_id,
            mode="both",
            proxy_sha256="sha_legacy_123",
            processing_params={"extended_ad": True, "general": True, "analysis_fps": 1.0},
        )
        self.assertTrue(created_ext)
        self.assertNotEqual(diff_ext.job_id, old_rec.job_id)

    # TEST 6 (D02): Aislamiento concurrente de BYOK sin mutar os.environ['GEMINI_API_KEY'] ni filtrar claves
    def test_06_d02_concurrent_byok_isolation_without_mutating_os_environ(self) -> None:
        st = server._DURABLE_STORAGE
        js = server._DURABLE_JOB_STORE
        cm = server._CHECKPOINT_MANAGER
        ti = server._TITLE_IDENTIFIER

        key_a = "AIzaSyTestKeyAAAAAAAAAAAAAAA111111"
        key_b = "AIzaSyTestKeyBBBBBBBBBBBBBBB222222"
        orig_env_key = os.environ.get("GEMINI_API_KEY")

        rec_a, _ = js.create_or_get_job(job_id="job_byok_a", work_id="local_byok_a", owner_id="uA", mode="ad")
        js.save_proxy(rec_a.job_id, _make_valid_mp4(b"BYOK_A"))
        rec_b, _ = js.create_or_get_job(job_id="job_byok_b", work_id="local_byok_b", owner_id="uB", mode="ad")
        js.save_proxy(rec_b.job_id, _make_valid_mp4(b"BYOK_B"))

        observed: dict[str, dict] = {}
        obs_lock = threading.Lock()
        barrier = threading.Barrier(2)

        def make_exec(label: str):
            def _exec(**kwargs):
                barrier.wait(timeout=10.0)
                with obs_lock:
                    observed[label] = {
                        "api_key": kwargs.get("api_key"),
                        "quota_scope": kwargs.get("quota_scope"),
                        "env_key_during": os.environ.get("GEMINI_API_KEY"),
                    }
                return (
                    [Segment(type="ad", start_sec=1.0, end_sec=3.0, speaker_id="AD", character_name="Narrador AD", voice_profile="narrator_ad", text=f"Ok {label}.")],
                    [f"Sum {label}."],
                )
            return _exec

        events: list[dict] = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(
                server.execute_durable_local_pipeline,
                rec_a.job_id,
                storage=st,
                job_store=js,
                checkpoint_manager=cm,
                title_identifier=ti,
                chunk_executor=make_exec("A"),
                duration_override=120.0,
                worker_id="w-a",
                byok_key=key_a,
                daily_token_limit=150_000,
                events_sink=events,
                target_overlay_root=self.cache_root,
            )
            fb = pool.submit(
                server.execute_durable_local_pipeline,
                rec_b.job_id,
                storage=st,
                job_store=js,
                checkpoint_manager=cm,
                title_identifier=ti,
                chunk_executor=make_exec("B"),
                duration_override=120.0,
                worker_id="w-b",
                byok_key=key_b,
                daily_token_limit=250_000,
                events_sink=events,
                target_overlay_root=self.cache_root,
            )
            self.assertEqual(fa.result().state, DurableJobState.COMPLETED)
            self.assertEqual(fb.result().state, DurableJobState.COMPLETED)

        self.assertEqual(observed["A"]["api_key"], key_a)
        self.assertEqual(observed["B"]["api_key"], key_b)
        self.assertNotEqual(observed["A"]["quota_scope"], observed["B"]["quota_scope"])
        self.assertEqual(observed["A"]["env_key_during"], orig_env_key)
        self.assertEqual(observed["B"]["env_key_during"], orig_env_key)
        self.assertEqual(os.environ.get("GEMINI_API_KEY"), orig_env_key)

        # Verificar que ninguna API key aparece en eventos ni en objetos almacenados
        events_dump = json.dumps(events)
        self.assertNotIn(key_a, events_dump)
        self.assertNotIn(key_b, events_dump)
        for k in st.list_keys(""):
            if k.endswith(".json"):
                raw_txt = (st.get_bytes(k) or b"").decode("utf-8", errors="ignore")
                self.assertNotIn(key_a, raw_txt)
                self.assertNotIn(key_b, raw_txt)

    # TEST 7 (D04): Lifespan con TestClient como context manager ejecuta recuperación automática al iniciar
    def test_07_d04_lifespan_auto_recovers_on_testclient_enter_without_manual_call(self) -> None:
        rec, _ = server._DURABLE_JOB_STORE.create_or_get_job(
            job_id="job_lifespan_auto",
            work_id="local_lifespan",
            owner_id="u_life",
            mode="ad",
            processing_params={"mode": "ad", "extended_ad": False, "general": True, "analysis_fps": 1.0},
        )
        server._DURABLE_JOB_STORE.save_proxy(rec.job_id, _make_valid_mp4(b"LIFESPAN_AUTO"))
        server._DURABLE_JOB_STORE.transition_state(rec.job_id, DurableJobState.RECOVERABLE)

        server._LOCAL_CHUNK_EXECUTOR_OVERRIDE = lambda **kw: (
            [Segment(type="ad", start_sec=1.0, end_sec=3.0, speaker_id="AD", character_name="Narrador AD", voice_profile="narrator_ad", text="Recuperado por lifespan.")],
            ["Sum lifespan."],
        )
        server._LOCAL_DURATION_OVERRIDE = 100.0

        with TestClient(server.app) as life_client:
            self.assertTrue(server._STARTUP_COMPLETED)
            # Verificar que segunda llamada a _run_startup_sequence no duplica inicialización
            second = server._run_startup_sequence()
            self.assertTrue(second["already_started"])

            deadline = time.time() + 6.0
            while time.time() < deadline:
                cur = server._DURABLE_JOB_STORE.get_job(rec.job_id)
                if cur is not None and cur.state == DurableJobState.COMPLETED:
                    break
                time.sleep(0.05)

            self.assertEqual(server._DURABLE_JOB_STORE.get_job(rec.job_id).state, DurableJobState.COMPLETED)
            self.assertEqual(life_client.get("/health").status_code, 200)

        # Tras shutdown ordenado, la bandera se reinicia limpia
        self.assertFalse(server._STARTUP_COMPLETED)


if __name__ == "__main__":
    unittest.main()
