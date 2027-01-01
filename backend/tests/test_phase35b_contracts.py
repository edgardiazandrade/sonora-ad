"""Pruebas deterministas de Fase 3.5B — Contratos de Estado, Almacenamiento y Concurrencia (30 escenarios).

Cubre:
- ObjectStorageAdapter (1..6)
- StateRepository (7..13)
- LeaseCoordinator y Fencing Tokens (14..24)
- Recuperación, checkpoints inmutables y compatibilidad HTTP/Android (25..30)

ADVERTENCIA: Todas las pruebas son locales y simuladas (0 R2 real, 0 PostgreSQL real, 0 Gemini real).
"""

from __future__ import annotations

import hashlib
import shutil
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

import server
from src.checkpoint_manager import BlockSpec, GeminiCheckpointManager
from src.durable_storage import (
    CorruptStoredObjectError,
    DurableJobState,
    DurableJobStore,
    LocalSimulatedObjectStorage,
    ObjectMeta,
    ObjectStorageAuthError,
    ObjectStorageConfigurationError,
    ObjectStorageIntegrityError,
    ObjectStorageNotFoundError,
    ObjectStorageTransientError,
    RetentionPolicy,
)
from src.lease_coordinator import (
    FencingTokenMismatchError,
    LocalLeaseCoordinator,
)
from src.state_repository import (
    CheckpointReference,
    InvalidStateTransitionError,
    LocalStateRepository,
    StateRepositoryError,
    hash_client_secret,
    verify_client_secret_hash,
)


class Phase35BObjectStorageContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="sonorad_p35b_obj_"))
        self.storage = LocalSimulatedObjectStorage(self._tmp / "store")

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    # Escenarios 1..6: put/get bytes, streaming, SHA-256, head_object/ObjectMeta, inexistente, errores diferenciados
    def test_01_to_06_object_storage_contract_streaming_meta_and_typed_errors(self) -> None:
        # 1. Guardar y recuperar bytes
        data = b"SONORAD_PROXY_SAMPLE_BYTES" * 100
        meta = self.storage.put_bytes("jobs/j1/sample.bin", data, content_type="application/octet-stream", metadata={"origin": "test"})
        self.assertIsInstance(meta, ObjectMeta)
        self.assertEqual(meta.size, len(data))
        self.assertEqual(meta.sha256, hashlib.sha256(data).hexdigest())
        self.assertTrue(meta.etag)
        self.assertEqual(meta.metadata.get("origin"), "test")
        self.assertEqual(self.storage.get_bytes("jobs/j1/sample.bin"), data)
        self.assertTrue(self.storage.object_exists("jobs/j1/sample.bin"))

        # 2 & 3. Escritura streaming + copy streaming + verificación SHA-256 streaming
        src_file = self._tmp / "stream_src.mp4"
        src_file.write_bytes(b"STREAM_CHUNK_" * 5000)
        s_meta = self.storage.put_file_streaming("jobs/j1/proxy/p.mp4", src_file, content_type="video/mp4", metadata={"kind": "proxy"})
        self.assertTrue(self.storage.verify_object_sha256_streaming("jobs/j1/proxy/p.mp4", s_meta.sha256))
        self.assertFalse(self.storage.verify_object_sha256_streaming("jobs/j1/proxy/p.mp4", "0" * 64))
        dst_file = self._tmp / "stream_dst.mp4"
        self.assertTrue(self.storage.copy_to_file_streaming("jobs/j1/proxy/p.mp4", dst_file))
        self.assertEqual(dst_file.read_bytes(), src_file.read_bytes())

        # 4. Metadatos con head_object (sin incluir sidecars en list_keys)
        head = self.storage.head_object("jobs/j1/proxy/p.mp4")
        self.assertIsNotNone(head)
        self.assertEqual(head.size, s_meta.size)
        self.assertEqual(head.sha256, s_meta.sha256)
        self.assertEqual(head.metadata.get("kind"), "proxy")
        self.assertGreater(head.last_modified, 0.0)
        self.assertNotIn("jobs/j1/proxy/.p.mp4.meta.json", self.storage.list_keys("jobs/"))

        # 5. Objeto inexistente -> None / False
        self.assertIsNone(self.storage.head_object("jobs/j1/missing.bin"))
        self.assertIsNone(self.storage.get_bytes("jobs/j1/missing.bin"))
        self.assertFalse(self.storage.object_exists("jobs/j1/missing.bin"))
        self.assertTrue(self.storage.delete_object("jobs/j1/sample.bin"))
        self.assertFalse(self.storage.object_exists("jobs/j1/sample.bin"))

        # 6. Errores diferenciados (integridad vs transitorio vs auth vs not_found vs config)
        self.storage.put_bytes("jobs/j1/bad.json", b"{corrupt_json", "application/json")
        with self.assertRaises(ObjectStorageIntegrityError):
            self.storage.get_json("jobs/j1/bad.json")
        self.assertTrue(issubclass(CorruptStoredObjectError, ObjectStorageIntegrityError))
        self.assertNotEqual(ObjectStorageNotFoundError, ObjectStorageAuthError)
        self.assertNotEqual(ObjectStorageTransientError, ObjectStorageConfigurationError)


class Phase35BStateRepositoryContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="sonorad_p35b_state_"))
        self.storage = LocalSimulatedObjectStorage(self._tmp / "store")
        self.job_store = DurableJobStore(self.storage)
        self.leases = LocalLeaseCoordinator(default_ttl_sec=60.0)
        self.repo = LocalStateRepository(self.job_store, self.leases, auth_pepper="test-pepper-only")

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    # Escenarios 7..13: trabajos, transiciones válidas/ilegales, ownership, credenciales, dedup, cuotas
    def test_07_to_13_state_repository_jobs_transitions_ownership_credentials_dedup_and_quotas(self) -> None:
        # 7 & 8. Crear, consultar y transiciones válidas
        rec, created = self.repo.create_job(
            job_id="j_state_1",
            work_id="local_w1",
            owner_id="inst_owner1",
            mode="ad",
            proxy_sha256="sha_abc",
            processing_params={"extended_ad": False, "general": True, "analysis_fps": 1.0},
        )
        self.assertTrue(created)
        self.assertEqual(self.repo.get_job("j_state_1").work_id, "local_w1")
        self.repo.update_job_state("j_state_1", DurableJobState.UPLOADED)
        self.repo.update_job_state("j_state_1", DurableJobState.QUEUED)
        self.repo.update_job_state("j_state_1", DurableJobState.ANALYZING)
        self.repo.update_job_progress("j_state_1", progress_percent=50, progress_message="Bloque 1/2", completed_blocks=1)
        self.assertEqual(self.repo.get_job("j_state_1").progress_percent, 50)
        self.repo.update_job_state("j_state_1", DurableJobState.GENERATING_MANIFEST)
        self.repo.update_job_state("j_state_1", DurableJobState.COMPLETED, manifest_key="manifests/local_w1/manifest.json")

        # 9. Rechazo de transición ilegal (COMPLETED -> ANALYZING o CREATED -> COMPLETED)
        with self.assertRaises(InvalidStateTransitionError):
            self.repo.update_job_state("j_state_1", DurableJobState.ANALYZING)
        self.repo.create_job(job_id="j_illegal", work_id="local_il", owner_id="inst_owner1")
        with self.assertRaises(InvalidStateTransitionError):
            self.repo.update_job_state("j_illegal", DurableJobState.COMPLETED)

        # 10. Ownership y autorización
        self.repo.save_package_owner("local_w1", "inst_owner1", job_id="j_state_1")
        self.assertTrue(self.repo.authorize_package_access("local_w1", "inst_owner1"))
        self.assertFalse(self.repo.authorize_package_access("local_w1", "inst_other"))
        self.assertFalse(self.repo.authorize_package_access("local_w1", ""))

        # 11. Credenciales correctas, incorrectas, rotación, revocación y migración sha256-legacy (0 texto plano)
        cred = self.repo.register_client(client_id="inst_c1", client_secret="super_secret_fake_1")
        self.assertEqual(cred.hash_scheme, "hmac-sha256-v1")
        self.assertNotIn("super_secret_fake_1", cred.model_dump_json())
        self.assertTrue(self.repo.verify_client_credentials("inst_c1", "super_secret_fake_1"))
        self.assertFalse(self.repo.verify_client_credentials("inst_c1", "wrong_secret"))
        rotated = self.repo.rotate_client_secret("inst_c1", "super_secret_fake_2")
        self.assertEqual(rotated.secret_version, 2)
        self.assertFalse(self.repo.verify_client_credentials("inst_c1", "super_secret_fake_1"))
        self.assertTrue(self.repo.verify_client_credentials("inst_c1", "super_secret_fake_2"))
        self.assertTrue(self.repo.revoke_client("inst_c1"))
        self.assertFalse(self.repo.verify_client_credentials("inst_c1", "super_secret_fake_2"))
        # Migración legacy SHA-256 sin pepper
        leg_hash, leg_scheme = hash_client_secret("legacy_secret", pepper="")
        self.assertEqual(leg_scheme, "sha256-legacy")
        self.assertTrue(verify_client_secret_hash("legacy_secret", leg_hash, "sha256-legacy"))

        # 12. Deduplicación respetando configuración
        dup = self.repo.find_duplicate_job(
            owner_id="inst_owner1",
            proxy_sha256="sha_abc",
            mode="ad",
            processing_params={"extended_ad": False, "general": True, "analysis_fps": 1.0},
        )
        self.assertIsNotNone(dup)
        self.assertEqual(dup.job_id, "j_state_1")
        no_dup = self.repo.find_duplicate_job(
            owner_id="inst_owner1",
            proxy_sha256="sha_abc",
            mode="ad",
            processing_params={"extended_ad": True, "general": True, "analysis_fps": 1.0},
        )
        self.assertIsNone(no_dup)

        # 13. Reserva, commit y liberación de cuotas
        res1 = self.repo.reserve_quota("2026-12-31", "server", 10_000)
        self.assertEqual(self.repo.get_quota("2026-12-31", "server").reserved_tokens, 10_000)
        q_after = self.repo.commit_quota(res1.reservation_id, prompt_tokens=7_000, output_tokens=1_500, total_tokens=8_500)
        self.assertEqual(q_after.total_tokens, 8_500)
        self.assertEqual(q_after.reserved_tokens, 0)
        self.assertEqual(q_after.requests, 1)
        res2 = self.repo.reserve_quota("2026-12-31", "server", 5_000)
        self.assertTrue(self.repo.release_quota(res2.reservation_id))
        self.assertEqual(self.repo.get_quota("2026-12-31", "server").reserved_tokens, 0)
        with self.assertRaises(StateRepositoryError):
            self.repo.reserve_quota("2026-12-31", "server", 999_999)


class Phase35BLeaseCoordinatorAndFencingTests(unittest.TestCase):
    # Escenarios 14..24: adquisición, rechazo, renovación, expiración, identidad completa, token 2, zombi rechazado, liberación, concurrencia
    def test_14_to_24_lease_coordinator_strict_rules_and_monotonic_fencing_tokens(self) -> None:
        coord = LocalLeaseCoordinator(default_ttl_sec=10.0)
        t0 = 1000.0

        # 14. Adquisición inicial con token 1
        r1 = coord.acquire("job_1", "worker-A", ttl_sec=10.0, now_ts=t0)
        self.assertTrue(r1.acquired)
        self.assertIsNotNone(r1.lease)
        self.assertEqual(r1.lease.fencing_token, 1)
        l1 = r1.lease

        # 15. Rechazo de segundo worker (y mismo worker en acquire) mientras está vigente
        r_other = coord.acquire("job_1", "worker-B", ttl_sec=10.0, now_ts=t0 + 2.0)
        self.assertFalse(r_other.acquired)
        self.assertEqual(r_other.rejection_reason, "lease_held_by_other_worker")
        r_same = coord.acquire("job_1", "worker-A", ttl_sec=10.0, now_ts=t0 + 2.0)
        self.assertFalse(r_same.acquired)
        self.assertEqual(r_same.rejection_reason, "lease_already_active_same_worker")

        # 16. Renovación legítima
        ren_ok = coord.renew("job_1", "worker-A", l1.lease_id, l1.fencing_token, ttl_sec=10.0, now_ts=t0 + 5.0)
        self.assertTrue(ren_ok.acquired)
        self.assertEqual(ren_ok.lease.expires_at, t0 + 15.0)

        # 18. Rechazo de worker_id correcto con lease_id incorrecto
        ren_bad_id = coord.renew("job_1", "worker-A", "wrong_lease_id", l1.fencing_token, ttl_sec=10.0, now_ts=t0 + 6.0)
        self.assertFalse(ren_bad_id.acquired)
        self.assertEqual(ren_bad_id.rejection_reason, "lease_id_mismatch")

        # 17. Rechazo de renovación con lease expirado (no resucitar lease vencido)
        ren_exp = coord.renew("job_1", "worker-A", l1.lease_id, l1.fencing_token, ttl_sec=10.0, now_ts=t0 + 20.0)
        self.assertFalse(ren_exp.acquired)
        self.assertEqual(ren_exp.rejection_reason, "lease_expired")

        # 19. Expiración y nueva adquisición con token 2 y lease_id distinto
        r2 = coord.acquire("job_1", "worker-B", ttl_sec=10.0, now_ts=t0 + 21.0)
        self.assertTrue(r2.acquired)
        l2 = r2.lease
        self.assertEqual(l2.fencing_token, 2)
        self.assertNotEqual(l2.lease_id, l1.lease_id)

        # 20. Rechazo de operaciones del worker antiguo con token 1
        self.assertFalse(coord.validate("job_1", "worker-A", l1.lease_id, 1, now_ts=t0 + 22.0))
        self.assertTrue(coord.validate("job_1", "worker-B", l2.lease_id, 2, now_ts=t0 + 22.0))

        # 22. Rechazo de liberación por worker ajeno o token viejo
        self.assertFalse(coord.release("job_1", "worker-A", l1.lease_id, 1))
        self.assertFalse(coord.release("job_1", "worker-B", "wrong_id", 2))

        # 21. Liberación por propietario legítimo
        self.assertTrue(coord.release("job_1", "worker-B", l2.lease_id, 2))
        self.assertIsNone(coord.get_active_lease("job_1", now_ts=t0 + 23.0))

        # 24. Monotonicidad estricta: siguiente adquisición recibe token 3
        r3 = coord.acquire("job_1", "worker-A", ttl_sec=10.0, now_ts=t0 + 24.0)
        self.assertTrue(r3.acquired)
        self.assertEqual(r3.lease.fencing_token, 3)

        # 23. Adquisiciones concurrentes simuladas -> exactamente 1 ganador
        def try_acq(idx: int):
            return coord.acquire("job_conc_35b", f"w-{idx}", ttl_sec=30.0, now_ts=5000.0)

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(try_acq, range(6)))
        winners = [r for r in results if r.acquired]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0].lease.fencing_token, 1)


class Phase35BRecoveryAndCompatibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="sonorad_p35b_rec_"))

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    # Escenarios 25..30: retención RECOVERABLE, checkpoint inmutable, generación antigua rechazada, reconstrucción local, compatibilidad HTTP
    def test_25_to_30_retention_immutable_checkpoints_reconstruction_and_http_compatibility(self) -> None:
        store_dir = self._tmp / "durable"
        st1 = LocalSimulatedObjectStorage(store_dir)
        js1 = DurableJobStore(st1)
        lc1 = LocalLeaseCoordinator(default_ttl_sec=5.0)
        repo1 = LocalStateRepository(js1, lc1)

        # 25. Política de retención protege RECOVERABLE y manifests
        policy = RetentionPolicy()
        self.assertTrue(policy.protect_recoverable)
        self.assertIsNone(policy.manifest_ttl_sec)
        self.assertIsNone(policy.fingerprint_sraf_ttl_sec)

        rec, _ = repo1.create_job(job_id="j_rec_35b", work_id="local_rec_35b", owner_id="u1", ttl_sec=1.0)
        js1.save_proxy(rec.job_id, b"PROXY_35B")
        repo1.update_job_state(rec.job_id, DurableJobState.RECOVERABLE)
        self.assertNotIn(rec.job_id, js1.cleanup_expired_jobs(now_ts=time.time() + 10_000.0))

        # 26 & 27. Checkpoint inmutable + rechazo de generación antigua (fencing_token 1 vs 2)
        acq1 = repo1.acquire_job_lease(rec.job_id, "worker-old", ttl_sec=1.0, now_ts=100.0)
        self.assertTrue(acq1.acquired)
        acq2 = repo1.acquire_job_lease(rec.job_id, "worker-new", ttl_sec=60.0, now_ts=105.0)
        self.assertTrue(acq2.acquired)
        self.assertEqual(acq2.lease.fencing_token, 2)

        # Worker nuevo confirma bloque 0 con token 2
        cp_new = CheckpointReference(
            block_id="j_rec_35b_b000",
            job_id=rec.job_id,
            work_id=rec.work_id,
            block_index=0,
            object_key="jobs/j_rec_35b/blocks/j_rec_35b_b000.json",
            fencing_token=2,
            params_fingerprint="m=both|ext=0|fps=1|gen=1",
            proxy_sha256=js1.get_job(rec.job_id).proxy_sha256,
            sha256="abc",
        )
        repo1.commit_checkpoint_reference(cp_new)

        # Worker zombi intenta confirmar bloque 0 o actualizar estado con token 1 -> FencingTokenMismatchError
        cp_zombie = cp_new.model_copy(update={"fencing_token": 1, "sha256": "zombie"})
        with self.assertRaises(FencingTokenMismatchError):
            repo1.commit_checkpoint_reference(cp_zombie)
        with self.assertRaises(FencingTokenMismatchError):
            repo1.update_job_state(rec.job_id, DurableJobState.ANALYZING, fencing_token=1)

        # 28 & 29. Persistencia local tras reconstrucción de componentes + compatibilidad con GeminiCheckpointManager
        cm1 = GeminiCheckpointManager(st1, js1)
        cm1.commit_block_result(
            job=js1.get_job(rec.job_id),
            spec=BlockSpec(block_index=0, start_sec=0.0, end_sec=120.0),
            model_used="gemini-3.5-flash-lite",
            result_json={"segments": [{"type": "ad", "start_sec": 1.0, "end_sec": 2.0, "text": "Ok."}]},
            params_fingerprint="m=both|ext=0|fps=1|gen=1",
            fencing_token=2,
        )
        st2 = LocalSimulatedObjectStorage(store_dir)
        js2 = DurableJobStore(st2)
        cm2 = GeminiCheckpointManager(st2, js2)
        reloaded_rec = js2.get_job(rec.job_id)
        self.assertIsNotNone(reloaded_rec)
        reloaded_cps = cm2.load_valid_completed_blocks(
            rec.job_id,
            reloaded_rec.proxy_sha256,
            expected_params_fingerprint="m=both|ext=0|fps=1|gen=1",
        )
        self.assertIn(0, reloaded_cps)
        self.assertEqual(reloaded_cps[0].fencing_token, 2)

        # 30. Compatibilidad de respuestas HTTP con Android (/health conserva contrato)
        client = TestClient(server.app)
        resp_health = client.get("/health")
        self.assertEqual(resp_health.status_code, 200)
        self.assertEqual(resp_health.json().get("status"), "ok")


if __name__ == "__main__":
    unittest.main()
