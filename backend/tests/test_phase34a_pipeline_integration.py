"""Pruebas de integración end-to-end de Fase 3.4A:
Ejecutan el pipeline real (`execute_durable_local_pipeline` -> `analyze_video_chunked` -> `export_overlay_package`)
con `LocalSimulatedObjectStorage`, ejecutor Gemini simulado y proveedor de identificación simulado (0 llamadas externas).
"""

from __future__ import annotations

import shutil
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from server import execute_durable_local_pipeline
from src.analyzer import Segment
from src.checkpoint_manager import GeminiCheckpointManager
from src.durable_storage import (
    DurableJobState,
    DurableJobStore,
    IncompatibleSchemaVersionError,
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


class _SimGrounding(GroundingProvider):
    def __init__(self, responder) -> None:
        self._responder = responder
        self.calls = 0

    def supports_grounding(self) -> bool:
        return True

    def identify_with_grounding(self, *, hints: LocalFilenameHints, extra_context_text: str = "", duration_sec: float | None = None) -> GroundingQueryResult:
        self.calls += 1
        return self._responder(hints, extra_context_text, duration_sec)


class Phase34APipelineIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="sonorad_p34a_"))
        self.durable_root = self._tmp / "durable_store"
        self.overlay_root = self._tmp / "overlays"
        self.overlay_root.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    # A + B: Flujo real completo + interrupción tras bloque 1 + reinicio + reanudación sin repetir bloque 1 + observabilidad
    def test_A_B_full_real_pipeline_recovery_without_repeating_valid_blocks(self) -> None:
        events: list[dict] = []
        storage1 = LocalSimulatedObjectStorage(self.durable_root)
        store1 = DurableJobStore(storage1)
        cm1 = GeminiCheckpointManager(storage1, store1)
        grounding = _SimGrounding(
            lambda h, c, d: GroundingQueryResult(
                grounding_available=True,
                raw_json={
                    "canonical_title": "El viaje de Chihiro",
                    "original_title": "Sen to Chihiro no Kamikakushi",
                    "localized_title": "El viaje de Chihiro",
                    "release_year": 2001,
                    "media_type": "movie",
                    "aliases": ["Spirited Away"],
                    "confidence": 0.96,
                },
                sources=[GroundingSource(url="https://www.themoviedb.org/movie/129", title="TMDB", domain="www.themoviedb.org")],
            )
        )
        ti1 = HomologousTitleIdentifier(storage1, grounding_provider=grounding)

        rec, _ = store1.create_or_get_job(
            job_id="job_int_001",
            work_id="local_chihiro_01",
            owner_id="owner_1",
            original_filename="Chihiro_1080p_dual.mp4",
            mode="both",
            processing_params={"mode": "both", "extended_ad": False, "general": True, "analysis_fps": 1.0, "chunk_sec": 240.0},
            events_sink=events,
        )
        store1.save_proxy(rec.job_id, b"\x00\x00\x00\x18ftypmp42FAKE_PROXY_DATA" * 80)

        run1_called_tags: list[str] = []

        def fail_on_chunk_2(**kwargs):
            tag = kwargs["chunk_tag"]
            offset = kwargs["offset"]
            run1_called_tags.append(tag)
            if tag == "02":
                raise RuntimeError("Fallo simulado en bloque 2")
            return (
                [
                    Segment(
                        type="ad",
                        start_sec=offset + 2.0,
                        end_sec=offset + 5.0,
                        speaker_id="AD",
                        character_name="Narrador AD",
                        voice_profile="narrator_ad",
                        text=f"Escena bloque {tag}.",
                    )
                ],
                [f"Resumen {tag}."],
            )

        with self.assertRaises(RuntimeError):
            execute_durable_local_pipeline(
                rec.job_id,
                storage=storage1,
                job_store=store1,
                checkpoint_manager=cm1,
                title_identifier=ti1,
                chunk_executor=fail_on_chunk_2,
                duration_override=500.0,  # 2 bloques de ~240s + 1 bloque restante = 3 bloques
                events_sink=events,
                target_overlay_root=self.overlay_root,
            )

        self.assertEqual(run1_called_tags, ["01", "02"])
        self.assertEqual(store1.get_job(rec.job_id).state, DurableJobState.RECOVERABLE)

        # Simular reinicio completo del backend (nuevas instancias sin caché RAM)
        storage2 = LocalSimulatedObjectStorage(self.durable_root)
        store2 = DurableJobStore(storage2)
        cm2 = GeminiCheckpointManager(storage2, store2)
        ti2 = HomologousTitleIdentifier(storage2, grounding_provider=grounding)
        store2.recover_interrupted_jobs_on_startup()

        run2_called_tags: list[str] = []

        def succeed_all(**kwargs):
            tag = kwargs["chunk_tag"]
            offset = kwargs["offset"]
            run2_called_tags.append(tag)
            return (
                [
                    Segment(
                        type="dialogue",
                        start_sec=offset + 10.0,
                        end_sec=offset + 13.0,
                        speaker_id="CHAR_1",
                        character_name="Chihiro",
                        voice_profile="female_young",
                        text=f"Diálogo bloque {tag}.",
                    )
                ],
                [f"Resumen {tag}."],
            )

        final_rec = execute_durable_local_pipeline(
            rec.job_id,
            storage=storage2,
            job_store=store2,
            checkpoint_manager=cm2,
            title_identifier=ti2,
            chunk_executor=succeed_all,
            duration_override=500.0,
            events_sink=events,
            target_overlay_root=self.overlay_root,
        )

        # Bloque 01 NO se reprocesó; solo se ejecutaron bloques 02 y 03
        self.assertEqual(final_rec.state, DurableJobState.COMPLETED)
        self.assertNotIn("01", run2_called_tags)
        self.assertIn("02", run2_called_tags)
        self.assertEqual(grounding.calls, 1, "Identificación debe reutilizarse desde caché sin repetir búsqueda")

        # Verificar manifest guardado en almacenamiento durable conserva video_id técnico + identification
        manifest = storage2.get_json(final_rec.manifest_key)
        self.assertIsNotNone(manifest)
        self.assertEqual(manifest["video_id"], "local_chihiro_01")
        self.assertEqual(manifest["title"], "El viaje de Chihiro")
        self.assertEqual(manifest["identification"]["identification_status"], "VERIFIED")
        self.assertEqual(manifest["identification"]["original_filename"], "Chihiro_1080p_dual.mp4")

        # Verificar eventos de observabilidad requeridos
        emitted_names = {e["event"] for e in events}
        for required_evt in (
            "JOB_CREATED",
            "JOB_STATE_PERSISTED",
            "PROXY_VERIFIED",
            "CHECKPOINT_FOUND",
            "CHECKPOINT_REUSED",
            "BLOCK_STARTED",
            "BLOCK_COMPLETED",
            "BLOCK_FAILED",
            "RECOVERY_STARTED",
            "RECOVERY_COMPLETED",
            "IDENTIFICATION_STARTED",
            "MANIFEST_COMMITTED",
            "JOB_COMPLETED",
        ):
            self.assertIn(required_evt, emitted_names, f"Falta evento estructurado {required_evt}")

    # C: Integridad (corrupción de checkpoint, eliminación, proxy ausente/alterado, esquema incompatible, cambio de parámetros)
    def test_C_integrity_corrupt_checkpoint_tampered_proxy_and_schema_version(self) -> None:
        storage = LocalSimulatedObjectStorage(self.durable_root)
        store = DurableJobStore(storage)
        cm = GeminiCheckpointManager(storage, store)
        ti = HomologousTitleIdentifier(storage, grounding_provider=None)

        # 1. Proxy ausente -> FAILED
        r_miss, _ = store.create_or_get_job(job_id="job_no_proxy", work_id="w_np", owner_id="u1")
        out_miss = execute_durable_local_pipeline(r_miss.job_id, storage=storage, job_store=store, checkpoint_manager=cm, title_identifier=ti)
        self.assertEqual(out_miss.state, DurableJobState.FAILED)
        self.assertEqual(out_miss.error_report["code"], "proxy_missing")

        # 2. Proxy modificado (SHA256 distinto) -> FAILED
        r_tamper, _ = store.create_or_get_job(job_id="job_tamper", work_id="w_t", owner_id="u1")
        pkey, _ = store.save_proxy(r_tamper.job_id, b"ORIGINAL_PROXY")
        storage.put_bytes(pkey, b"MODIFIED_PROXY")
        out_tamper = execute_durable_local_pipeline(r_tamper.job_id, storage=storage, job_store=store, checkpoint_manager=cm, title_identifier=ti)
        self.assertEqual(out_tamper.state, DurableJobState.FAILED)
        self.assertEqual(out_tamper.error_report["code"], "proxy_hash_mismatch")

        # 3. Versión de esquema incompatible -> IncompatibleSchemaVersionError
        storage.put_json(store.job_state_key("job_bad_schema"), {"job_id": "job_bad_schema", "schema_version": 99})
        with self.assertRaises(IncompatibleSchemaVersionError):
            store.get_job("job_bad_schema")

        # 4. Checkpoint corrupto o con parámetros incompatibles se rechaza y reprocesa
        events: list[dict] = []
        r_cor, _ = store.create_or_get_job(
            job_id="job_corrupt_cp",
            work_id="w_cor",
            owner_id="u1",
            mode="ad",
            processing_params={"mode": "ad", "extended_ad": True, "general": True, "analysis_fps": 1.0, "chunk_sec": 240.0},
        )
        _, psha = store.save_proxy(r_cor.job_id, b"GOOD_PROXY_BYTES")
        bad_key = cm.block_object_key(r_cor.job_id, cm.build_block_id(r_cor.job_id, psha, 0, 0.0, 120.0))
        storage.put_bytes(bad_key, b"{broken_json", "application/json")
        reprocessed: list[str] = []

        def ok_exec(**kwargs):
            reprocessed.append(kwargs["chunk_tag"])
            return ([Segment(type="ad", start_sec=1.0, end_sec=3.0, speaker_id="AD", character_name="AD", voice_profile="narrator_ad", text="Ok.")], ["Sum."])

        res_cor = execute_durable_local_pipeline(
            r_cor.job_id,
            storage=storage,
            job_store=store,
            checkpoint_manager=cm,
            title_identifier=ti,
            chunk_executor=ok_exec,
            duration_override=120.0,
            events_sink=events,
            target_overlay_root=self.overlay_root,
        )
        self.assertEqual(res_cor.state, DurableJobState.COMPLETED)
        self.assertEqual(reprocessed, ["01"])
        self.assertTrue(any(e["event"] == "CHECKPOINT_REJECTED" for e in events))

    # D: Concurrencia (dos recuperaciones simultáneas del mismo trabajo)
    def test_D_concurrent_recovery_requests_exclude_each_other_cleanly(self) -> None:
        storage = LocalSimulatedObjectStorage(self.durable_root)
        store = DurableJobStore(storage)
        cm = GeminiCheckpointManager(storage, store)
        ti = HomologousTitleIdentifier(storage, grounding_provider=None)

        rec, _ = store.create_or_get_job(job_id="job_conc_rec", work_id="w_cr", owner_id="u1", original_filename="clip.mp4")
        store.save_proxy(rec.job_id, b"CONCURRENT_PROXY")
        call_count = 0
        lock = threading.Lock()

        def slow_exec(**kwargs):
            nonlocal call_count
            time.sleep(0.05)
            with lock:
                call_count += 1
            return ([Segment(type="ad", start_sec=1.0, end_sec=2.0, speaker_id="AD", character_name="AD", voice_profile="narrator_ad", text="Ok.")], ["Sum."])

        def attempt(wid: str):
            try:
                return execute_durable_local_pipeline(
                    rec.job_id,
                    storage=storage,
                    job_store=store,
                    checkpoint_manager=cm,
                    title_identifier=ti,
                    chunk_executor=slow_exec,
                    duration_override=100.0,
                    worker_id=wid,
                    target_overlay_root=self.overlay_root,
                ).state
            except RuntimeError:
                return "LEASE_REJECTED"

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(attempt, "w1")
            f2 = pool.submit(attempt, "w2")
            r1, r2 = f1.result(), f2.result()

        self.assertEqual(call_count, 1, "El bloque solo debe ejecutarse una vez")
        self.assertIn(DurableJobState.COMPLETED, (r1, r2))

    # E: Confirmación manual del usuario (USER_CONFIRMED) sin alterar identidad técnica
    def test_E_user_confirmation_preserves_technical_identity(self) -> None:
        storage = LocalSimulatedObjectStorage(self.durable_root)
        ti = HomologousTitleIdentifier(storage, grounding_provider=None)
        initial = ti.identify(identity_key="sha_user_1", original_filename="video_final_02.mp4")
        self.assertEqual(initial.identification_status, IdentificationStatus.UNRESOLVED)

        confirmed = ti.confirm_by_user(
            identity_key="sha_user_1",
            canonical_title="Mi Vecino Totoro",
            release_year=1988,
            media_type="movie",
        )
        self.assertEqual(confirmed.identification_status, IdentificationStatus.USER_CONFIRMED)
        self.assertEqual(confirmed.original_filename, "video_final_02.mp4")
        self.assertEqual(confirmed.canonical_title, "Mi Vecino Totoro")
        self.assertEqual(confirmed.release_year, 1988)
        self.assertEqual(ti.get_cached("sha_user_1").identification_status, IdentificationStatus.USER_CONFIRMED)


if __name__ == "__main__":
    unittest.main()
