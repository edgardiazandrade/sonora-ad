"""Pruebas automatizadas de Fases 3.2, 3.3 y 3.6:
- Persistencia durable y recuperación ante reinicio (adaptador local simulado, 0 R2 real).
- Checkpoints por bloque de Gemini, verificación de lectura, idempotencia y concurrencia.
- Identificación homologada de películas/series con respuestas simuladas (0 llamadas reales a Gemini/Google Search).
"""

from __future__ import annotations

import shutil
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from src.checkpoint_manager import BlockSpec, GeminiCheckpointManager
from src.durable_storage import (
    CorruptStoredObjectError,
    DurableJobState,
    DurableJobStore,
    LocalSimulatedObjectStorage,
    OptimisticLockError,
)
from src.title_identification import (
    GroundingProvider,
    GroundingQueryResult,
    GroundingSource,
    HomologousTitleIdentifier,
    IdentificationStatus,
    LocalFilenameHints,
    VerificationMethod,
    extract_local_filename_hints,
)


class _FakeGroundingProvider(GroundingProvider):
    def __init__(self, *, supported: bool = True, responder=None) -> None:
        self._supported = supported
        self._responder = responder
        self.calls: int = 0

    def supports_grounding(self) -> bool:
        return self._supported

    def identify_with_grounding(
        self,
        *,
        hints: LocalFilenameHints,
        extra_context_text: str = "",
        duration_sec: float | None = None,
    ) -> GroundingQueryResult:
        self.calls += 1
        if self._responder is None:
            return GroundingQueryResult(grounding_available=True, raw_json=None)
        return self._responder(hints, extra_context_text, duration_sec)


class TestDurablePersistenceAndCheckpoints(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="sonorad_phase3_"))
        self.durable_root = self._tmp / "durable_sim_store"
        self.ephemeral_work_dir = self._tmp / "ephemeral_work_job"
        self.ephemeral_work_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _sample_blocks(self) -> list[BlockSpec]:
        return [
            BlockSpec(block_index=0, start_sec=0.0, end_sec=480.0),
            BlockSpec(block_index=1, start_sec=480.0, end_sec=960.0),
            BlockSpec(block_index=2, start_sec=960.0, end_sec=1440.0),
        ]

    # Escenario completo 1..11: crear -> proxy -> bloque 1 & 2 -> reinicio -> recuperar -> no repetir 1 & 2 -> bloque 3 -> manifest -> borrar temp -> leer manifest
    def test_full_restart_recovery_does_not_repeat_completed_blocks_and_survives_temp_cleanup(self) -> None:
        storage1 = LocalSimulatedObjectStorage(self.durable_root)
        store1 = DurableJobStore(storage1)
        mgr1 = GeminiCheckpointManager(storage1, store1)

        rec, created = store1.create_or_get_job(
            job_id="job_restart_001",
            work_id="local_ep1",
            owner_id="client_A",
            total_blocks=3,
        )
        self.assertTrue(created)
        proxy_key, proxy_sha = store1.save_proxy(rec.job_id, b"FAKE_MP4_PROXY_BYTES_480P" * 50)
        self.assertTrue(storage1.exists(proxy_key))

        # Simular escritura en directorio temporal efímero del trabajo
        (self.ephemeral_work_dir / "temp_chunk.mp4").write_bytes(b"temp")

        calls_run1: list[int] = []

        def runner_fail_on_block2(job, spec: BlockSpec):
            calls_run1.append(spec.block_index)
            if spec.block_index == 2:
                raise RuntimeError("Simulated container crash at block 2 (87%)")
            return "gemini-3.5-flash-lite", {
                "segments": [{"type": "ad", "start_sec": spec.start_sec + 5.0, "end_sec": spec.start_sec + 8.0, "text": f"Bloque {spec.block_index}"}],
                "summary": f"Resumen bloque {spec.block_index}",
            }

        res1 = mgr1.run_or_resume_job(
            job_id="job_restart_001",
            planned_blocks=self._sample_blocks(),
            block_runner=runner_fail_on_block2,
            manifest_builder=lambda j, cps: {"video_id": j.work_id, "segments": [s for c in cps for s in c.result_json["segments"]]},
        )
        self.assertEqual(res1.final_state, DurableJobState.RECOVERABLE)
        self.assertEqual(calls_run1, [0, 1, 2])
        self.assertEqual(res1.executed_blocks, [0, 1])

        # Simular eliminación completa del directorio temporal y reinicio del backend (nuevas instancias sin caché RAM)
        shutil.rmtree(self.ephemeral_work_dir)
        self.assertFalse(self.ephemeral_work_dir.exists())

        storage2 = LocalSimulatedObjectStorage(self.durable_root)
        store2 = DurableJobStore(storage2)
        mgr2 = GeminiCheckpointManager(storage2, store2)
        store2.recover_interrupted_jobs_on_startup()

        recovered = store2.get_job("job_restart_001")
        self.assertIsNotNone(recovered)
        self.assertEqual(recovered.state, DurableJobState.RECOVERABLE)
        self.assertEqual(recovered.proxy_sha256, proxy_sha)

        calls_run2: list[int] = []

        def runner_ok(job, spec: BlockSpec):
            calls_run2.append(spec.block_index)
            return "gemini-3.5-flash-lite", {
                "segments": [{"type": "dialogue", "start_sec": spec.start_sec + 10.0, "end_sec": spec.start_sec + 13.0, "text": f"Bloque {spec.block_index}"}],
                "summary": f"Resumen bloque {spec.block_index}",
            }

        res2 = mgr2.run_or_resume_job(
            job_id="job_restart_001",
            planned_blocks=self._sample_blocks(),
            block_runner=runner_ok,
            manifest_builder=lambda j, cps: {"video_id": j.work_id, "segments": [s for c in cps for s in c.result_json["segments"]]},
        )
        self.assertEqual(res2.final_state, DurableJobState.COMPLETED)
        # Bloques 0 y 1 NO se repiten; solo se ejecuta el bloque 2
        self.assertEqual(res2.reused_blocks, [0, 1])
        self.assertEqual(res2.executed_blocks, [2])
        self.assertEqual(calls_run2, [2])
        self.assertIsNotNone(res2.manifest_key)

        manifest = storage2.get_json(res2.manifest_key)
        self.assertIsNotNone(manifest)
        self.assertEqual(len(manifest["segments"]), 3)

        # Reejecutar trabajo ya completado -> 0 llamadas a Gemini (idempotente)
        calls_run3: list[int] = []
        res3 = mgr2.run_or_resume_job(
            job_id="job_restart_001",
            planned_blocks=self._sample_blocks(),
            block_runner=lambda j, s: (calls_run3.append(s.block_index) or "m", {"segments": []}),
            manifest_builder=lambda j, cps: {},
        )
        self.assertEqual(res3.final_state, DurableJobState.COMPLETED)
        self.assertEqual(calls_run3, [])

    def test_corrupt_json_missing_object_proxy_hash_mismatch_and_optimistic_lock(self) -> None:
        storage = LocalSimulatedObjectStorage(self.durable_root)
        store = DurableJobStore(storage)
        mgr = GeminiCheckpointManager(storage, store)

        # Objeto inexistente -> None
        self.assertIsNone(storage.get_json("jobs/does_not_exist/state.json"))

        # JSON corrupto -> CorruptStoredObjectError
        storage.put_bytes("jobs/corrupt/state.json", b"{not_valid_json", "application/json")
        with self.assertRaises(CorruptStoredObjectError):
            storage.get_json("jobs/corrupt/state.json")

        # Bloque corrupto se ignora y se reprocesa limpiamente
        rec, _ = store.create_or_get_job(job_id="job_corrupt_blk", work_id="w_c", owner_id="u1", total_blocks=1)
        proxy_key, proxy_sha = store.save_proxy(rec.job_id, b"VALID_PROXY_DATA")
        bad_blk_id = mgr.build_block_id(rec.job_id, proxy_sha, 0, 0.0, 480.0)
        storage.put_bytes(mgr.block_object_key(rec.job_id, bad_blk_id), b"{corrupt", "application/json")
        self.assertEqual(mgr.load_valid_completed_blocks(rec.job_id, proxy_sha), {})

        # Conflicto de versión optimista
        curr = store.get_job(rec.job_id)
        with self.assertRaises(OptimisticLockError):
            store.transition_state(rec.job_id, DurableJobState.ANALYZING, expected_version=curr.version + 99)

        # Proxy con hash alterado -> FAILED sin ejecutar Gemini
        storage.put_bytes(proxy_key, b"TAMPERED_BYTES")
        res = mgr.run_or_resume_job(
            job_id=rec.job_id,
            planned_blocks=[BlockSpec(block_index=0, start_sec=0.0, end_sec=480.0)],
            block_runner=lambda j, s: ("m", {"segments": []}),
            manifest_builder=lambda j, cps: {},
        )
        self.assertEqual(res.final_state, DurableJobState.FAILED)
        self.assertEqual(res.error, "proxy_hash_mismatch")

    def test_concurrent_workers_dedup_requests_and_expiration_cleanup(self) -> None:
        storage = LocalSimulatedObjectStorage(self.durable_root)
        store = DurableJobStore(storage)
        mgr = GeminiCheckpointManager(storage, store)

        # Duplicación de solicitudes (mismo owner + proxy_sha256 + mode) -> devuelve mismo job
        rec1, c1 = store.create_or_get_job(job_id="job_dup_1", work_id="w1", owner_id="u1", proxy_sha256="abc123", mode="both")
        rec2, c2 = store.create_or_get_job(job_id="job_dup_2", work_id="w1", owner_id="u1", proxy_sha256="abc123", mode="both")
        self.assertTrue(c1)
        self.assertFalse(c2)
        self.assertEqual(rec1.job_id, rec2.job_id)

        # Dos workers concurrentes sobre el mismo trabajo no ejecutan el mismo bloque dos veces
        rec_c, _ = store.create_or_get_job(job_id="job_conc", work_id="w_conc", owner_id="u1", total_blocks=2)
        store.save_proxy(rec_c.job_id, b"PROXY_CONCURRENT")
        exec_lock = threading.Lock()
        executed_log: list[tuple[str, int]] = []

        def run_worker(wid: str):
            def slow_runner(j, s: BlockSpec):
                time.sleep(0.03)
                with exec_lock:
                    executed_log.append((wid, s.block_index))
                return "gemini-3.5-flash-lite", {
                    "segments": [{"type": "ad", "start_sec": s.start_sec + 1.0, "end_sec": s.start_sec + 2.0, "text": "ok"}],
                }

            return mgr.run_or_resume_job(
                job_id=rec_c.job_id,
                planned_blocks=[BlockSpec(block_index=0, start_sec=0.0, end_sec=300.0), BlockSpec(block_index=1, start_sec=300.0, end_sec=600.0)],
                block_runner=slow_runner,
                manifest_builder=lambda j, cps: {"video_id": j.work_id, "segments": [x for c in cps for x in c.result_json["segments"]]},
                worker_id=wid,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(run_worker, "w-1")
            f2 = pool.submit(run_worker, "w-2")
            f1.result()
            f2.result()

        block_indices = [b for _, b in executed_log]
        self.assertEqual(sorted(block_indices), [0, 1], "Cada bloque debe ejecutarse exactamente una vez entre workers concurrentes")

        # Limpieza de trabajos expirados conserva manifests definitivos
        rec_exp, _ = store.create_or_get_job(job_id="job_exp", work_id="w_exp", owner_id="u1", ttl_sec=1.0)
        store.transition_state(rec_exp.job_id, DurableJobState.COMPLETED, manifest_key="manifests/w_exp/manifest.json")
        storage.put_json("manifests/w_exp/manifest.json", {"video_id": "w_exp"})
        cleaned = store.cleanup_expired_jobs(now_ts=time.time() + 100.0)
        self.assertIn("job_exp", cleaned)
        self.assertTrue(storage.exists("manifests/w_exp/manifest.json"))


class TestHomologousTitleIdentification(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="sonorad_phase36_"))
        self.storage = LocalSimulatedObjectStorage(self._tmp / "id_store")

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    # 1. Título claro + 2. Abreviado + 3. Genérico + 5. Serie S02E04
    def test_local_filename_hints_and_no_grounding_fallback(self) -> None:
        h_clear = extract_local_filename_hints("Inception.2010.1080p.BluRay.x264.mp4", duration_sec=8880.0)
        self.assertEqual(h_clear.cleaned_title, "Inception")
        self.assertEqual(h_clear.release_year, 2010)
        self.assertEqual(h_clear.media_type_hint, "movie")
        self.assertFalse(h_clear.is_generic_or_ambiguous)

        h_gen = extract_local_filename_hints("video_final_02.mp4")
        self.assertTrue(h_gen.is_generic_or_ambiguous)

        h_ser = extract_local_filename_hints("S02E04_720p_WEBRip.mkv", folder_name="Dark")
        self.assertEqual(h_ser.season_number, 2)
        self.assertEqual(h_ser.episode_number, 4)
        self.assertEqual(h_ser.cleaned_title, "Dark")

        # 9. Gemini sin grounding disponible -> fallback honesto sin simular búsqueda
        no_ground = _FakeGroundingProvider(supported=False)
        identifier = HomologousTitleIdentifier(self.storage, grounding_provider=no_ground)
        m_gen = identifier.identify(identity_key="work_gen", original_filename="pelicula_1080p_dual_audio.mp4")
        self.assertEqual(m_gen.identification_status, IdentificationStatus.UNRESOLVED)
        self.assertEqual(m_gen.verification_method, VerificationMethod.NONE)
        self.assertEqual(m_gen.original_filename, "pelicula_1080p_dual_audio.mp4")
        self.assertEqual(no_ground.calls, 0)

        m_clear = identifier.identify(identity_key="work_clear", original_filename="Inception.2010.1080p.mp4")
        self.assertEqual(m_clear.identification_status, IdentificationStatus.PROBABLE)
        self.assertEqual(m_clear.verification_method, VerificationMethod.LOCAL_METADATA)
        self.assertIsNone(m_clear.canonical_title)  # Sin verificación externa no marca VERIFIED

    # 4. Dos películas mismo título distinto año + 7. Ambigua + 8. Sin resultados + 10. JSON incompleto + 11. Contradictorias
    def test_ambiguous_unresolved_incomplete_and_contradictory_grounding(self) -> None:
        # 4 y 7: Dos películas con el mismo título y distinto año -> AMBIGUOUS
        ambig_provider = _FakeGroundingProvider(
            responder=lambda h, c, d: GroundingQueryResult(
                grounding_available=True,
                raw_json={
                    "media_type": "movie",
                    "confidence": 0.45,
                    "ambiguous_candidates": [{"title": "Dune", "year": 1984}, {"title": "Dune", "year": 2021}],
                },
                sources=[GroundingSource(url="https://www.imdb.com/find?q=dune", title="IMDb", domain="www.imdb.com")],
            )
        )
        res_amb = HomologousTitleIdentifier(self.storage, ambig_provider).identify(identity_key="w_dune", original_filename="Dune.mp4")
        self.assertEqual(res_amb.identification_status, IdentificationStatus.AMBIGUOUS)
        self.assertIsNone(res_amb.canonical_title)

        # 8 y 10: Sin resultados / JSON incompleto -> UNRESOLVED conservando original_filename
        empty_provider = _FakeGroundingProvider(responder=lambda h, c, d: GroundingQueryResult(grounding_available=True, raw_json=None))
        res_unres = HomologousTitleIdentifier(self.storage, empty_provider).identify(identity_key="w_empty", original_filename="anime_episodio_05.mkv")
        self.assertEqual(res_unres.identification_status, IdentificationStatus.UNRESOLVED)
        self.assertEqual(res_unres.original_filename, "anime_episodio_05.mkv")

        # 11: Fuentes contradictorias -> AMBIGUOUS
        conflict_provider = _FakeGroundingProvider(
            responder=lambda h, c, d: GroundingQueryResult(
                grounding_available=True,
                raw_json={"canonical_title": "Obra X", "conflicting_sources": True, "confidence": 0.90},
                sources=[GroundingSource(url="https://a.example", title="A", domain="a.example")],
            )
        )
        res_conf = HomologousTitleIdentifier(self.storage, conflict_provider).identify(identity_key="w_conf", original_filename="obra_x.mp4")
        self.assertEqual(res_conf.identification_status, IdentificationStatus.AMBIGUOUS)

    # 6. Título original y localizado distintos + 12. Caché de identificación + reutilización de serie
    def test_verified_localized_title_search_and_caching_without_repeated_calls(self) -> None:
        verified_provider = _FakeGroundingProvider(
            responder=lambda h, c, d: GroundingQueryResult(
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
                search_queries=["Spirited Away 2001 official title"],
            )
        )
        identifier = HomologousTitleIdentifier(self.storage, verified_provider)
        m1 = identifier.identify(identity_key="sha_chihiro", original_filename="Chihiro_1080p_dual.mkv")
        self.assertEqual(m1.identification_status, IdentificationStatus.VERIFIED)
        self.assertEqual(m1.canonical_title, "El viaje de Chihiro")
        self.assertEqual(m1.original_title, "Sen to Chihiro no Kamikakushi")
        self.assertEqual(m1.release_year, 2001)
        self.assertEqual(m1.verification_method, VerificationMethod.GOOGLE_SEARCH_GROUNDING)
        self.assertEqual(verified_provider.calls, 1)

        # Búsqueda por título oficial, original, localizado y alias
        self.assertTrue(HomologousTitleIdentifier.matches_search_query(m1, "Chihiro"))
        self.assertTrue(HomologousTitleIdentifier.matches_search_query(m1, "Kamikakushi"))
        self.assertTrue(HomologousTitleIdentifier.matches_search_query(m1, "Spirited Away"))

        # Segunda llamada (reapertura/reanudación) reutiliza caché -> 0 llamadas extra
        m2 = identifier.identify(identity_key="sha_chihiro", original_filename="Chihiro_1080p_dual.mkv")
        self.assertEqual(m2.canonical_title, "El viaje de Chihiro")
        self.assertEqual(verified_provider.calls, 1)

        # Serie verificada: episodio 2 reutiliza identidad de serie sin búsqueda web adicional
        series_provider = _FakeGroundingProvider(
            responder=lambda h, c, d: GroundingQueryResult(
                grounding_available=True,
                raw_json={
                    "canonical_title": "Frieren: Más allá del final del viaje",
                    "original_title": "Sousou no Frieren",
                    "localized_title": "Frieren: Más allá del final del viaje",
                    "release_year": 2023,
                    "media_type": "series",
                    "season_number": 1,
                    "episode_number": 1,
                    "aliases": ["Frieren"],
                    "confidence": 0.95,
                },
                sources=[GroundingSource(url="https://www.themoviedb.org/tv/209867", title="TMDB", domain="www.themoviedb.org")],
            )
        )
        ser_id = HomologousTitleIdentifier(self.storage, series_provider)
        ep1 = ser_id.identify(identity_key="frieren_ep1", original_filename="Frieren.S01E01.1080p.mkv")
        ep2 = ser_id.identify(identity_key="frieren_ep2", original_filename="Frieren.S01E02.1080p.mkv")
        self.assertEqual(ep1.identification_status, IdentificationStatus.VERIFIED)
        self.assertEqual(ep2.canonical_title, "Frieren: Más allá del final del viaje")
        self.assertEqual(ep2.episode_number, 2)
        self.assertIsNone(ep2.episode_title)  # No inventa título del episodio
        self.assertEqual(series_provider.calls, 1, "No debe repetir búsqueda web para el episodio 2 de una serie ya identificada")


if __name__ == "__main__":
    unittest.main()
