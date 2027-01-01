"""Pruebas de Integración Real Extremo a Extremo — Fase 3.5G.

Valida el pipeline durable completo contra PostgreSQL 16.16 REAL con DOS INSTANCIAS FastAPI
independientes en procesos Python independientes (`multiprocessing.get_context("spawn")`):
- PostgresStateRepository + PostgresLeaseCoordinator (fencing atómico dentro de la misma transacción SQL).
- ObjectStorageAdapter (local simulado compartido en disco temporal).
- GeminiCheckpointManager con verificación real de SHA-256 y tamaño.
- Ciclo de vida FastAPI real (`lifespan`) y endpoints HTTP (`POST /jobs/upload`, `GET /jobs/{job_id}`,
  `POST /jobs/{job_id}/cancel`, `GET /tracks/youtube/{video_id}`).

Requiere opt-in explícito: `SONORA_POSTGRES_RUN_REAL_TESTS=1` y `SONORA_POSTGRES_TEST_DSN`.
"""

from __future__ import annotations

import hashlib
import importlib.util
import multiprocessing
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from src.analyzer import Segment
from src.checkpoint_manager import BlockSpec, GeminiCheckpointManager
from src.durable_storage import (
    DurableJobState,
    DurableJobStore,
    LocalSimulatedObjectStorage,
)
from src.lease_coordinator import FencingTokenMismatchError, LeaseError, LeaseExpiredError
from src.postgres_lease_coordinator import PostgresLeaseCoordinator
from src.postgres_state_repository import PostgresConfig, PostgresStateRepository
from src.state_repository import (
    CheckpointReference,
    StateRepositoryUnavailableError,
)


def _real_pg_enabled() -> bool:
    if (os.getenv("SONORA_POSTGRES_RUN_REAL_TESTS") or "").strip() != "1":
        return False
    dsn = (os.getenv("SONORA_POSTGRES_TEST_DSN") or "").strip()
    has_driver = bool(importlib.util.find_spec("psycopg") or importlib.util.find_spec("psycopg2"))
    return bool(dsn and has_driver)


def _test_dsn() -> str:
    return (os.getenv("SONORA_POSTGRES_TEST_DSN") or "").strip()


def _test_pepper() -> str:
    return (os.getenv("SONORA_CREDENTIAL_PEPPER") or "local-validation-pepper-35g").strip()


def _make_ad_seg(start_sec: float, end_sec: float, text: str) -> Segment:
    return Segment(
        type="ad",
        start_sec=start_sec,
        end_sec=end_sec,
        speaker_id="AD",
        character_name="Narrador AD",
        voice_profile="narrator_ad",
        text=text,
    )


def _pg_backend_pid(dsn: str) -> int:
    import psycopg

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            return int(cur.fetchone()[0])


def _build_pg_stack(storage_dir: str, dsn: str, pepper: str, *, ttl_sec: float = 120.0):
    storage = LocalSimulatedObjectStorage(Path(storage_dir))
    job_store = DurableJobStore(storage)
    cfg = PostgresConfig(dsn=dsn, credential_pepper=pepper)
    leases = PostgresLeaseCoordinator(cfg, default_ttl_sec=ttl_sec)
    repo = PostgresStateRepository(cfg, lease_coordinator=leases)
    cm = GeminiCheckpointManager(storage, job_store, state_repository=repo, lease_coordinator=leases, job_lease_ttl_sec=ttl_sec)
    return storage, job_store, leases, repo, cm


# ---------------------------------------------------------------------------
# Workers multiproceso independientes (Instancias FastAPI y Workers reales)
# ---------------------------------------------------------------------------

def _mp_instance_a_upload_and_complete(
    storage_dir: str,
    cache_dir: str,
    work_dir: str,
    dsn: str,
    pepper: str,
    mp4_bytes: bytes,
    out_q,
) -> None:
    os.environ["SONORA_STATE_BACKEND"] = "postgres"
    os.environ["SONORA_POSTGRES_DSN"] = dsn
    os.environ["SONORA_CREDENTIAL_PEPPER"] = pepper
    os.environ["SONORA_DURABLE_STORE_DIR"] = storage_dir

    from fastapi.testclient import TestClient
    import server as srv

    storage, job_store, leases, repo, cm = _build_pg_stack(storage_dir, dsn, pepper)
    executed: list[str] = []

    def _chunk_exec(**kwargs):
        tag = kwargs["chunk_tag"]
        executed.append(tag)
        off = float(kwargs["offset"])
        return ([_make_ad_seg(off + 1.0, off + 3.0, f"Narración InstA bloque {tag}")], [f"Sum {tag}"])

    with (
        patch.object(srv, "_DURABLE_STORAGE", storage),
        patch.object(srv, "_DURABLE_JOB_STORE", job_store),
        patch.object(srv, "_LEASE_COORDINATOR", leases),
        patch.object(srv, "_STATE_REPOSITORY", repo),
        patch.object(srv, "_STATE_BACKEND", "postgres"),
        patch.object(srv, "_CHECKPOINT_MANAGER", cm),
        patch.object(srv, "CACHE_ROOT", Path(cache_dir)),
        patch.object(srv, "JOBS_WORK_ROOT", Path(work_dir)),
        patch.object(srv, "_LOCAL_CHUNK_EXECUTOR_OVERRIDE", _chunk_exec),
        patch.object(srv, "_LOCAL_DURATION_OVERRIDE", 120.0),
        patch.object(srv, "_JOBS", {}),
        patch.object(srv, "_ENQUEUED_DURABLE_JOBS", set()),
        patch.object(srv, "_CANCELLED_JOBS", set()),
        patch.object(srv, "_STARTUP_COMPLETED", False),
    ):
        with TestClient(srv.app) as client:
            reg = client.post("/auth/register").json()
            headers = {
                "X-Client-Id": reg["client_id"],
                "Authorization": f"Bearer {reg['client_secret']}",
            }
            # Escenario 1 + Escenario 10 (idempotencia HTTP: subir dos veces mismo archivo)
            up1 = client.post(
                "/jobs/upload?mode=both&extended_ad=false",
                headers={**headers, "Content-Type": "video/mp4", "X-Filename": "DemoPG_proxy_480p.mp4"},
                content=mp4_bytes,
            )
            up2 = client.post(
                "/jobs/upload?mode=both&extended_ad=false",
                headers={**headers, "Content-Type": "video/mp4", "X-Filename": "DemoPG_proxy_480p.mp4"},
                content=mp4_bytes,
            )
            j1 = up1.json()
            j2 = up2.json()
            job_id = j1["job_id"]
            video_id = j1["video_id"]

            final_view = None
            for _ in range(120):
                r = client.get(f"/jobs/{job_id}", headers=headers)
                if r.status_code == 200:
                    final_view = r.json()
                    if final_view["status"] in ("completed", "failed", "cancelled"):
                        break
                time.sleep(0.05)

            out_q.put(
                {
                    "os_pid": os.getpid(),
                    "pg_backend_pid": _pg_backend_pid(dsn),
                    "up1_status": up1.status_code,
                    "up2_status": up2.status_code,
                    "job_id_1": job_id,
                    "job_id_2": j2.get("job_id"),
                    "video_id": video_id,
                    "client_id": reg["client_id"],
                    "client_secret": reg["client_secret"],
                    "final_status": final_view["status"] if final_view else None,
                    "executed": executed,
                }
            )


def _mp_instance_b_verify_http_and_pg(
    storage_dir: str,
    cache_dir: str,
    work_dir: str,
    dsn: str,
    pepper: str,
    job_id: str,
    video_id: str,
    client_id: str,
    client_secret: str,
    out_q,
) -> None:
    os.environ["SONORA_STATE_BACKEND"] = "postgres"
    os.environ["SONORA_POSTGRES_DSN"] = dsn
    os.environ["SONORA_CREDENTIAL_PEPPER"] = pepper

    from fastapi.testclient import TestClient
    import server as srv

    storage, job_store, leases, repo, cm = _build_pg_stack(storage_dir, dsn, pepper)
    with (
        patch.object(srv, "_DURABLE_STORAGE", storage),
        patch.object(srv, "_DURABLE_JOB_STORE", job_store),
        patch.object(srv, "_LEASE_COORDINATOR", leases),
        patch.object(srv, "_STATE_REPOSITORY", repo),
        patch.object(srv, "_STATE_BACKEND", "postgres"),
        patch.object(srv, "_CHECKPOINT_MANAGER", cm),
        patch.object(srv, "CACHE_ROOT", Path(cache_dir)),
        patch.object(srv, "JOBS_WORK_ROOT", Path(work_dir)),
        patch.object(srv, "_JOBS", {}),
        patch.object(srv, "_ENQUEUED_DURABLE_JOBS", set()),
        patch.object(srv, "_STARTUP_COMPLETED", False),
    ):
        with TestClient(srv.app) as client:
            headers = {"X-Client-Id": client_id, "Authorization": f"Bearer {client_secret}"}
            st_resp = client.get(f"/jobs/{job_id}", headers=headers)
            tr_resp = client.get(f"/tracks/youtube/{video_id}", headers=headers)
            rec = repo.get_job(job_id)
            refs = repo.list_checkpoint_references(job_id)
            hashes_ok = all(storage.verify_object_sha256_streaming(r.object_key, r.sha256) for r in refs)
            out_q.put(
                {
                    "os_pid": os.getpid(),
                    "pg_backend_pid": _pg_backend_pid(dsn),
                    "job_http_status": st_resp.status_code,
                    "job_state": rec.state.value if rec else None,
                    "tracks_http_status": tr_resp.status_code,
                    "has_segments": bool(tr_resp.json().get("manifest", {}).get("segments")) if tr_resp.status_code == 200 else False,
                    "ref_count": len(refs),
                    "hashes_ok": hashes_ok,
                    "manifest_exists": bool(rec and rec.manifest_key and storage.exists(rec.manifest_key)),
                }
            )


def _mp_compete_execute_pipeline(
    storage_dir: str,
    overlay_dir: str,
    dsn: str,
    pepper: str,
    job_id: str,
    worker_id: str,
    ttl_sec: float,
    barrier,
    out_q,
) -> None:
    import server as srv

    storage, job_store, leases, repo, cm = _build_pg_stack(storage_dir, dsn, pepper, ttl_sec=ttl_sec)
    executed: list[str] = []
    events: list[dict[str, Any]] = []

    def _chunk_exec(**kwargs):
        tag = kwargs["chunk_tag"]
        executed.append(tag)
        off = float(kwargs["offset"])
        return ([_make_ad_seg(off + 1.0, off + 3.0, f"Bloque {tag} por {worker_id}")], [f"Sum {tag}"])

    if barrier is not None:
        barrier.wait(timeout=15.0)
    try:
        final_rec = srv.execute_durable_local_pipeline(
            job_id,
            storage=storage,
            job_store=job_store,
            checkpoint_manager=cm,
            state_repository=repo,
            lease_coordinator=leases,
            chunk_executor=_chunk_exec,
            duration_override=500.0,
            chunk_sec=240.0,
            worker_id=worker_id,
            events_sink=events,
            target_overlay_root=Path(overlay_dir),
            apply_device_alignment=False,
            lease_ttl_sec=ttl_sec,
        )
        out_q.put(
            {
                "worker_id": worker_id,
                "os_pid": os.getpid(),
                "pg_backend_pid": _pg_backend_pid(dsn),
                "ok": True,
                "state": final_rec.state.value,
                "executed": executed,
                "reused": [e["block_index"] for e in events if e.get("event") == "CHECKPOINT_REUSED"],
            }
        )
    except Exception as exc:
        out_q.put(
            {
                "worker_id": worker_id,
                "os_pid": os.getpid(),
                "pg_backend_pid": _pg_backend_pid(dsn),
                "ok": False,
                "error_type": type(exc).__name__,
                "executed": executed,
            }
        )


def _mp_crash_after_block0_pg(
    storage_dir: str,
    overlay_dir: str,
    dsn: str,
    pepper: str,
    job_id: str,
    worker_id: str,
    ttl_sec: float,
    out_q,
) -> None:
    import server as srv

    storage, job_store, leases, repo, cm = _build_pg_stack(storage_dir, dsn, pepper, ttl_sec=ttl_sec)
    executed: list[str] = []

    def _chunk_exec(**kwargs):
        tag = kwargs["chunk_tag"]
        executed.append(tag)
        if tag == "02":
            out_q.put({"os_pid": os.getpid(), "pg_backend_pid": _pg_backend_pid(dsn), "executed": list(executed), "crashed_at": tag})
            out_q.close()
            out_q.join_thread()
            os._exit(0)
        off = float(kwargs["offset"])
        return ([_make_ad_seg(off + 1.0, off + 3.0, f"Bloque {tag} pre-crash")], [f"Sum {tag}"])

    srv.execute_durable_local_pipeline(
        job_id,
        storage=storage,
        job_store=job_store,
        checkpoint_manager=cm,
        state_repository=repo,
        lease_coordinator=leases,
        chunk_executor=_chunk_exec,
        duration_override=500.0,
        chunk_sec=240.0,
        worker_id=worker_id,
        target_overlay_root=Path(overlay_dir),
        apply_device_alignment=False,
        lease_ttl_sec=ttl_sec,
    )


def _mp_zombie_same_worker_id(
    storage_dir: str,
    dsn: str,
    pepper: str,
    job_id: str,
    same_worker_id: str,
    stale_lease_id: str,
    stale_token: int,
    out_q,
) -> None:
    storage, job_store, leases, repo, cm = _build_pg_stack(storage_dir, dsn, pepper)
    job = repo.get_job(job_id)
    assert job is not None
    spec = BlockSpec(block_index=0, start_sec=0.0, end_sec=240.0)

    cp_err = ""
    try:
        cm.commit_block_result(
            job=job,
            spec=spec,
            model_used="gemini-sim",
            result_json={"segments": [_make_ad_seg(1.0, 2.0, "zombie same worker_id").model_dump()], "summary": "z"},
            params_fingerprint="m=both|ext=0|fps=1|gen=1",
            worker_id=same_worker_id,
            require_job_lease=True,
            lease_id=stale_lease_id,
            fencing_token=stale_token,
        )
    except (FencingTokenMismatchError, LeaseError) as exc:
        cp_err = type(exc).__name__

    prog_err = ""
    try:
        repo.update_job_state(
            job_id,
            DurableJobState.ANALYZING,
            fencing_token=stale_token,
            worker_id=same_worker_id,
            lease_id=stale_lease_id,
            progress_percent=88,
            progress_message="zombie progress",
        )
    except (FencingTokenMismatchError, LeaseError) as exc:
        prog_err = type(exc).__name__

    comp_err = ""
    try:
        repo.mark_job_completed(
            job_id,
            manifest_key="manifests/zombie/manifest.json",
            fencing_token=stale_token,
            worker_id=same_worker_id,
            lease_id=stale_lease_id,
        )
    except (FencingTokenMismatchError, LeaseError) as exc:
        comp_err = type(exc).__name__

    out_q.put(
        {
            "os_pid": os.getpid(),
            "pg_backend_pid": _pg_backend_pid(dsn),
            "cp_err": cp_err,
            "prog_err": prog_err,
            "comp_err": comp_err,
        }
    )


def _mp_race_commit_vs_acquire(
    storage_dir: str,
    dsn: str,
    pepper: str,
    job_id: str,
    role: str,
    stale_lease_id: str,
    barrier,
    out_q,
) -> None:
    storage, job_store, leases, repo, _ = _build_pg_stack(storage_dir, dsn, pepper)
    barrier.wait(timeout=15.0)
    if role == "A_commit":
        ref = CheckpointReference(
            block_id="race_b0",
            job_id=job_id,
            work_id="w_race",
            block_index=0,
            object_key=f"jobs/{job_id}/blocks/race_b0_g1.json",
            fencing_token=1,
            params_fingerprint="m=both",
            proxy_sha256="r" * 64,
            sha256="s" * 64,
        )
        try:
            repo.commit_checkpoint_reference(ref, worker_id="w-A", lease_id=stale_lease_id)
            out_q.put({"role": role, "os_pid": os.getpid(), "committed": True})
        except (FencingTokenMismatchError, LeaseExpiredError) as exc:
            out_q.put({"role": role, "os_pid": os.getpid(), "committed": False, "err": type(exc).__name__})
    else:
        acq = leases.acquire(job_id, "w-B", ttl_sec=60.0)
        out_q.put(
            {
                "role": role,
                "os_pid": os.getpid(),
                "acquired": acq.acquired,
                "token": acq.lease.fencing_token if acq.lease else None,
            }
        )


def _mp_dual_lifespan_recovery(
    storage_dir: str,
    cache_dir: str,
    work_dir: str,
    dsn: str,
    pepper: str,
    job_id: str,
    instance_name: str,
    barrier,
    out_q,
) -> None:
    os.environ["SONORA_STATE_BACKEND"] = "postgres"
    os.environ["SONORA_POSTGRES_DSN"] = dsn
    os.environ["SONORA_CREDENTIAL_PEPPER"] = pepper

    from fastapi.testclient import TestClient
    import server as srv

    storage, job_store, leases, repo, cm = _build_pg_stack(storage_dir, dsn, pepper)
    executed: list[str] = []

    def _chunk_exec(**kwargs):
        tag = kwargs["chunk_tag"]
        executed.append(tag)
        off = float(kwargs["offset"])
        return ([_make_ad_seg(off + 1.0, off + 3.0, f"Lifespan {instance_name} b{tag}")], [f"Sum {tag}"])

    with (
        patch.object(srv, "_DURABLE_STORAGE", storage),
        patch.object(srv, "_DURABLE_JOB_STORE", job_store),
        patch.object(srv, "_LEASE_COORDINATOR", leases),
        patch.object(srv, "_STATE_REPOSITORY", repo),
        patch.object(srv, "_STATE_BACKEND", "postgres"),
        patch.object(srv, "_CHECKPOINT_MANAGER", cm),
        patch.object(srv, "CACHE_ROOT", Path(cache_dir)),
        patch.object(srv, "JOBS_WORK_ROOT", Path(work_dir)),
        patch.object(srv, "_LOCAL_CHUNK_EXECUTOR_OVERRIDE", _chunk_exec),
        patch.object(srv, "_LOCAL_DURATION_OVERRIDE", 120.0),
        patch.object(srv, "_JOBS", {}),
        patch.object(srv, "_ENQUEUED_DURABLE_JOBS", set()),
        patch.object(srv, "_STARTUP_COMPLETED", False),
    ):
        barrier.wait(timeout=15.0)
        with TestClient(srv.app):
            for _ in range(120):
                cur = repo.get_job(job_id)
                if cur is not None and cur.state == DurableJobState.COMPLETED:
                    break
                time.sleep(0.05)
    out_q.put(
        {
            "instance": instance_name,
            "os_pid": os.getpid(),
            "pg_backend_pid": _pg_backend_pid(dsn),
            "executed": executed,
        }
    )


def _mp_worker_cancel_race_pg(
    storage_dir: str,
    overlay_dir: str,
    dsn: str,
    pepper: str,
    job_id: str,
    b0_evt,
    cancel_evt,
    out_q,
) -> None:
    import server as srv

    storage, job_store, leases, repo, cm = _build_pg_stack(storage_dir, dsn, pepper)
    executed: list[str] = []

    def _chunk_exec(**kwargs):
        tag = kwargs["chunk_tag"]
        executed.append(tag)
        off = float(kwargs["offset"])
        if tag == "02":
            b0_evt.set()
            cancel_evt.wait(timeout=15.0)
        return ([_make_ad_seg(off + 1.0, off + 3.0, f"Bloque {tag}")], [f"Sum {tag}"])

    def _is_cancelled() -> bool:
        cur = repo.get_job(job_id)
        return cur is not None and cur.state == DurableJobState.CANCELLED

    rec = srv.execute_durable_local_pipeline(
        job_id,
        storage=storage,
        job_store=job_store,
        checkpoint_manager=cm,
        state_repository=repo,
        lease_coordinator=leases,
        chunk_executor=_chunk_exec,
        duration_override=500.0,
        chunk_sec=240.0,
        worker_id="w-cancel-pg",
        target_overlay_root=Path(overlay_dir),
        cancel_check=_is_cancelled,
        apply_device_alignment=False,
    )
    out_q.put({"os_pid": os.getpid(), "final_state": rec.state.value, "executed": executed})


def _mp_cancel_job_in_pg(dsn: str, pepper: str, job_id: str, owner_id: str, b0_evt, cancel_evt, out_q) -> None:
    b0_evt.wait(timeout=15.0)
    cfg = PostgresConfig(dsn=dsn, credential_pepper=pepper)
    repo = PostgresStateRepository(cfg, lease_coordinator=PostgresLeaseCoordinator(cfg))
    rec = repo.cancel_job(job_id, owner_id=owner_id)
    out_q.put({"os_pid": os.getpid(), "cancelled_state": rec.state.value})
    cancel_evt.set()


# ---------------------------------------------------------------------------
# Suite Real Extremo a Extremo (Escenarios 1 a 12)
# ---------------------------------------------------------------------------

@unittest.skipUnless(
    _real_pg_enabled(),
    "Requiere PostgreSQL 16 local real con SONORA_POSTGRES_RUN_REAL_TESTS=1 y SONORA_POSTGRES_TEST_DSN.",
)
class Phase35GDurablePipelineRealTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import psycopg

        cls.dsn = _test_dsn()
        cls.pepper = _test_pepper()
        cls.mp_ctx = multiprocessing.get_context("spawn")
        cls._tmp = tempfile.TemporaryDirectory(prefix="sonorad_35g_real_", ignore_cleanup_errors=True)
        cls.root = Path(cls._tmp.name)
        cls.storage_dir = cls.root / "storage"
        cls.cache_dir = cls.root / "cache"
        cls.work_dir = cls.root / "work"
        cls.storage_dir.mkdir(parents=True, exist_ok=True)
        cls.cache_dir.mkdir(parents=True, exist_ok=True)
        cls.work_dir.mkdir(parents=True, exist_ok=True)

        with psycopg.connect(cls.dsn, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DROP TABLE IF EXISTS job_leases, job_fencing_counters, quota_reservations, quota_records, "
                    "package_owners, client_credentials, checkpoint_references, jobs, schema_migrations CASCADE"
                )
        cls.storage, cls.job_store, cls.leases, cls.repo, cls.cm = _build_pg_stack(
            str(cls.storage_dir), cls.dsn, cls.pepper
        )
        cls.repo.apply_migrations()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def _seed_pg_job(self, job_id: str, work_id: str, owner_id: str = "cli_35g") -> str:
        proxy = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + job_id.encode("utf-8") + (b"X" * 2048)
        psha = hashlib.sha256(proxy).hexdigest()
        pkey = DurableJobStore.proxy_object_key(job_id, psha)
        self.storage.put_bytes(pkey, proxy, content_type="video/mp4")
        self.repo.create_job(
            job_id=job_id,
            work_id=work_id,
            owner_id=owner_id,
            source_kind="local",
            mode="both",
            original_filename=f"{job_id}.mp4",
            proxy_sha256=psha,
            processing_params={"mode": "both", "extended_ad": False, "general": True, "analysis_fps": 1.0},
        )
        self.repo.update_job_state(job_id, DurableJobState.UPLOADED, proxy_sha256=psha, proxy_key=pkey)
        self.repo.update_job_state(job_id, DurableJobState.QUEUED)
        self.repo.save_package_owner(work_id, owner_id, source_type="local", job_id=job_id)
        return psha

    def test_01_scenarios_1_9_10_normal_flow_idempotency_and_full_restart_two_fastapi_instances(self) -> None:
        """Escenarios 1, 9 y 10: Instancia A sube (x2 idempotente) y completa; Instancia B verifica HTTP y PostgreSQL tras reinicio."""
        mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"Z" * 4096)
        qa = self.mp_ctx.Queue()
        pa = self.mp_ctx.Process(
            target=_mp_instance_a_upload_and_complete,
            args=(str(self.storage_dir), str(self.cache_dir), str(self.work_dir), self.dsn, self.pepper, mp4, qa),
        )
        pa.start()
        pa.join(timeout=30)
        self.assertEqual(pa.exitcode, 0)
        ra = qa.get(timeout=5)
        self.assertEqual(ra["up1_status"], 200)
        self.assertEqual(ra["up2_status"], 200)
        self.assertEqual(ra["job_id_1"], ra["job_id_2"], "Idempotencia HTTP debe devolver el mismo job_id")
        self.assertEqual(ra["final_status"], "completed")

        # Instancia B independiente (nuevo proceso OS + nuevo FastAPI lifespan) verifica estado, manifest y hashes
        qb = self.mp_ctx.Queue()
        pb = self.mp_ctx.Process(
            target=_mp_instance_b_verify_http_and_pg,
            args=(
                str(self.storage_dir),
                str(self.cache_dir),
                str(self.work_dir),
                self.dsn,
                self.pepper,
                ra["job_id_1"],
                ra["video_id"],
                ra["client_id"],
                ra["client_secret"],
                qb,
            ),
        )
        pb.start()
        pb.join(timeout=25)
        self.assertEqual(pb.exitcode, 0)
        rb = qb.get(timeout=5)
        print(f"[PG35G_S1_S9_S10] A={ra['os_pid']}/{ra['pg_backend_pid']} B={rb['os_pid']}/{rb['pg_backend_pid']} refs={rb['ref_count']}")
        self.assertNotEqual(ra["os_pid"], rb["os_pid"])
        self.assertEqual(rb["job_http_status"], 200)
        self.assertEqual(rb["job_state"], DurableJobState.COMPLETED.value)
        self.assertEqual(rb["tracks_http_status"], 200)
        self.assertTrue(rb["has_segments"])
        self.assertTrue(rb["hashes_ok"])
        self.assertTrue(rb["manifest_exists"])

    def test_02_scenario2_two_instances_compete_same_job(self) -> None:
        """Escenario 2: Dos procesos independientes compiten en Barrier(2) por el mismo trabajo."""
        self._seed_pg_job("pg35g_s2", "local_35g_s2")
        b = self.mp_ctx.Barrier(2)
        q = self.mp_ctx.Queue()
        p1 = self.mp_ctx.Process(
            target=_mp_compete_execute_pipeline,
            args=(str(self.storage_dir), str(self.cache_dir), self.dsn, self.pepper, "pg35g_s2", "inst-A", 60.0, b, q),
        )
        p2 = self.mp_ctx.Process(
            target=_mp_compete_execute_pipeline,
            args=(str(self.storage_dir), str(self.cache_dir), self.dsn, self.pepper, "pg35g_s2", "inst-B", 60.0, b, q),
        )
        p1.start()
        p2.start()
        p1.join(timeout=30)
        p2.join(timeout=30)
        r = [q.get(timeout=5), q.get(timeout=5)]
        exec_workers = [x for x in r if len(x["executed"]) > 0]
        self.assertEqual(len(exec_workers), 1, r)
        self.assertEqual(exec_workers[0]["state"], DurableJobState.COMPLETED.value)

    def test_03_scenario3_crash_recovery_reuses_postgres_checkpoint(self) -> None:
        """Escenario 3: Proceso A cae abruptamente (os._exit) en bloque 02; Proceso B recupera reutilizando bloque 01."""
        self._seed_pg_job("pg35g_s3", "local_35g_s3")
        qa = self.mp_ctx.Queue()
        pa = self.mp_ctx.Process(
            target=_mp_crash_after_block0_pg,
            args=(str(self.storage_dir), str(self.cache_dir), self.dsn, self.pepper, "pg35g_s3", "worker-A", 0.5, qa),
        )
        pa.start()
        pa.join(timeout=20)
        ra = qa.get(timeout=5)
        self.assertEqual(ra["crashed_at"], "02")

        time.sleep(0.75)  # expiración real en reloj PostgreSQL
        qb = self.mp_ctx.Queue()
        pb = self.mp_ctx.Process(
            target=_mp_compete_execute_pipeline,
            args=(str(self.storage_dir), str(self.cache_dir), self.dsn, self.pepper, "pg35g_s3", "worker-B", 60.0, None, qb),
        )
        pb.start()
        pb.join(timeout=25)
        rb = qb.get(timeout=5)
        print(f"[PG35G_S3] CRASHED={ra} RECOVERED={rb}")
        self.assertTrue(rb["ok"])
        self.assertEqual(rb["state"], DurableJobState.COMPLETED.value)
        self.assertIn(0, rb["reused"])
        self.assertNotIn("01", rb["executed"])
        self.assertIn("02", rb["executed"])
        self.assertGreaterEqual(self.leases.current_fencing_token("pg35g_s3"), 2)

    def test_04_scenario4_zombie_with_same_worker_id_rejected_atomically(self) -> None:
        """Escenario 4 (OBLIGATORIO): Trabajador zombi con MISMO worker_id pero lease_id/token antiguos es rechazado."""
        self._seed_pg_job("pg35g_s4", "local_35g_s4")
        same_wid = "shared-worker-id"
        acq1 = self.leases.acquire("pg35g_s4", same_wid, ttl_sec=0.4)
        assert acq1.acquired and acq1.lease is not None
        self.assertEqual(acq1.lease.fencing_token, 1)
        self.repo.update_job_state(
            "pg35g_s4",
            DurableJobState.ANALYZING,
            fencing_token=1,
            worker_id=same_wid,
            lease_id=acq1.lease.lease_id,
        )

        time.sleep(0.65)
        # B adquiere usando EXACTAMENTE EL MISMO worker_id
        acq2 = self.leases.acquire("pg35g_s4", same_wid, ttl_sec=60.0)
        assert acq2.acquired and acq2.lease is not None
        self.assertEqual(acq2.lease.fencing_token, 2)
        self.assertNotEqual(acq2.lease.lease_id, acq1.lease.lease_id)

        qz = self.mp_ctx.Queue()
        pz = self.mp_ctx.Process(
            target=_mp_zombie_same_worker_id,
            args=(str(self.storage_dir), self.dsn, self.pepper, "pg35g_s4", same_wid, acq1.lease.lease_id, 1, qz),
        )
        pz.start()
        pz.join(timeout=20)
        rz = qz.get(timeout=5)
        print(f"[PG35G_S4_ZOMBIE_SAME_WID] {rz}")
        self.assertTrue(bool(rz["cp_err"]))
        self.assertTrue(bool(rz["prog_err"]))
        self.assertTrue(bool(rz["comp_err"]))
        # Lease de B (token 2) y estado intactos
        self.assertTrue(self.leases.validate("pg35g_s4", same_wid, acq2.lease.lease_id, 2))
        cur = self.repo.get_job("pg35g_s4")
        assert cur is not None
        self.assertEqual(cur.state, DurableJobState.ANALYZING)

    def test_05_scenarios_5_6_7_race_orphan_and_corrupt_checkpoint_integrity(self) -> None:
        """Escenarios 5, 6 y 7: carrera escritura/expiración serializada en PG, objeto huérfano y detección de SHA/size corrupto."""
        # Escenario 5: carrera entre commit de A (token 1 expirado) y acquire de B (token 2)
        psha5 = self._seed_pg_job("pg35g_s5", "local_35g_s5")
        acq5 = self.leases.acquire("pg35g_s5", "w-A", ttl_sec=0.35)
        assert acq5.lease is not None
        time.sleep(0.55)
        b5 = self.mp_ctx.Barrier(2)
        q5 = self.mp_ctx.Queue()
        pa = self.mp_ctx.Process(
            target=_mp_race_commit_vs_acquire,
            args=(str(self.storage_dir), self.dsn, self.pepper, "pg35g_s5", "A_commit", acq5.lease.lease_id, b5, q5),
        )
        pb = self.mp_ctx.Process(
            target=_mp_race_commit_vs_acquire,
            args=(str(self.storage_dir), self.dsn, self.pepper, "pg35g_s5", "B_acquire", acq5.lease.lease_id, b5, q5),
        )
        pa.start()
        pb.start()
        pa.join(timeout=20)
        pb.join(timeout=20)
        r5 = {x["role"]: x for x in [q5.get(timeout=5), q5.get(timeout=5)]}
        self.assertFalse(r5["A_commit"]["committed"])
        self.assertTrue(r5["B_acquire"]["acquired"])
        self.assertEqual(r5["B_acquire"]["token"], 2)

        # Escenario 6 (huérfano) y Escenario 7 (corrupción SHA-256 / tamaño)
        psha6 = self._seed_pg_job("pg35g_s67", "local_35g_s67")
        acq6 = self.leases.acquire("pg35g_s67", "w-67", ttl_sec=60.0)
        assert acq6.lease is not None
        self.repo.update_job_state("pg35g_s67", DurableJobState.ANALYZING, fencing_token=1, worker_id="w-67", lease_id=acq6.lease.lease_id)
        job6 = self.repo.get_job("pg35g_s67")
        assert job6 is not None
        cp0 = self.cm.commit_block_result(
            job=job6,
            spec=BlockSpec(block_index=0, start_sec=0.0, end_sec=240.0),
            model_used="gemini-sim",
            result_json={"segments": [_make_ad_seg(1.0, 2.0, "integro").model_dump()], "summary": "ok"},
            params_fingerprint="m=both",
            worker_id="w-67",
            require_job_lease=True,
            lease_id=acq6.lease.lease_id,
            fencing_token=1,
        )
        # Objeto huérfano en bloque 1 sin registro SQL
        orphan_key = self.cm.block_object_key("pg35g_s67", "orphan_b1", fencing_token=1)
        self.storage.put_json(
            orphan_key,
            {
                "block_id": "orphan_b1",
                "job_id": "pg35g_s67",
                "work_id": "local_35g_s67",
                "proxy_sha256": psha6,
                "params_fingerprint": "m=both",
                "block_index": 1,
                "start_sec": 240.0,
                "end_sec": 480.0,
                "model_used": "gemini-sim",
                "validation_status": "VALID",
                "result_json": {"segments": [_make_ad_seg(241.0, 242.0, "orphan").model_dump()]},
                "fencing_token": 1,
            },
        )
        valid_before = self.cm.load_valid_completed_blocks("pg35g_s67", psha6, "m=both")
        self.assertEqual(sorted(valid_before.keys()), [0])

        # Escenario 7: truncar/alterar físicamente el objeto del bloque 0 -> rechazado por tamaño/SHA-256
        key0 = self.cm.block_object_key("pg35g_s67", cp0.block_id, fencing_token=1)
        self.storage.put_bytes(key0, b'{"truncated": true}')
        events: list[dict[str, Any]] = []
        valid_after = self.cm.load_valid_completed_blocks("pg35g_s67", psha6, "m=both", events_sink=events)
        self.assertEqual(valid_after, {})
        self.assertTrue(any(e.get("reason") in ("size_mismatch", "sha256_mismatch") for e in events))

    def test_06_scenario8_dual_fastapi_lifespan_simultaneous_recovery(self) -> None:
        """Escenario 8: Dos instancias FastAPI inician simultáneamente y recuperan un trabajo RECOVERABLE sin duplicar."""
        self._seed_pg_job("pg35g_s8", "local_35g_s8")
        self.repo.mark_job_recoverable("pg35g_s8", progress_message="Pendiente para recuperación dual.")

        b8 = self.mp_ctx.Barrier(2)
        q8 = self.mp_ctx.Queue()
        p1 = self.mp_ctx.Process(
            target=_mp_dual_lifespan_recovery,
            args=(str(self.storage_dir), str(self.cache_dir), str(self.work_dir), self.dsn, self.pepper, "pg35g_s8", "fast-A", b8, q8),
        )
        p2 = self.mp_ctx.Process(
            target=_mp_dual_lifespan_recovery,
            args=(str(self.storage_dir), str(self.cache_dir), str(self.work_dir), self.dsn, self.pepper, "pg35g_s8", "fast-B", b8, q8),
        )
        p1.start()
        p2.start()
        p1.join(timeout=30)
        p2.join(timeout=30)
        r8 = [q8.get(timeout=5), q8.get(timeout=5)]
        print(f"[PG35G_S8_DUAL_LIFESPAN] {r8}")
        exec_instances = [x for x in r8 if len(x["executed"]) > 0]
        self.assertEqual(len(exec_instances), 1, r8)
        cur = self.repo.get_job("pg35g_s8")
        assert cur is not None
        self.assertEqual(cur.state, DurableJobState.COMPLETED)

    def test_07_scenarios_11_12_concurrent_cancellation_and_postgres_outage(self) -> None:
        """Escenarios 11 y 12: cancelación concurrente conserva checkpoints; caída de PostgreSQL no degrada a SQLite."""
        psha11 = self._seed_pg_job("pg35g_s11", "local_35g_s11", owner_id="cli_s11")
        b0_evt = self.mp_ctx.Event()
        c_evt = self.mp_ctx.Event()
        qw = self.mp_ctx.Queue()
        qc = self.mp_ctx.Queue()
        pw = self.mp_ctx.Process(
            target=_mp_worker_cancel_race_pg,
            args=(str(self.storage_dir), str(self.cache_dir), self.dsn, self.pepper, "pg35g_s11", b0_evt, c_evt, qw),
        )
        pc = self.mp_ctx.Process(
            target=_mp_cancel_job_in_pg,
            args=(self.dsn, self.pepper, "pg35g_s11", "cli_s11", b0_evt, c_evt, qc),
        )
        pw.start()
        pc.start()
        pw.join(timeout=25)
        pc.join(timeout=25)
        rw = qw.get(timeout=5)
        rc = qc.get(timeout=5)
        self.assertEqual(rc["cancelled_state"], DurableJobState.CANCELLED.value)
        self.assertEqual(rw["final_state"], DurableJobState.CANCELLED.value)
        # Checkpoint del bloque 0 sigue preservado en PostgreSQL
        refs11 = self.repo.list_checkpoint_references("pg35g_s11")
        self.assertEqual([r.block_index for r in refs11], [0])

        # Escenario 12: Fallo de PostgreSQL durante escritura protegida -> error explícito, 0 fallback a SQLite
        bad_cfg = PostgresConfig(
            dsn="postgresql://postgres:bad@127.0.0.1:59999/no_such_db",
            credential_pepper=self.pepper,
            connect_timeout_sec=1,
        )
        bad_lc = PostgresLeaseCoordinator(bad_cfg)
        bad_repo = PostgresStateRepository(bad_cfg, lease_coordinator=bad_lc)
        with self.assertRaises(StateRepositoryUnavailableError):
            bad_repo.update_job_state("pg35g_s11", DurableJobState.ANALYZING)


if __name__ == "__main__":
    unittest.main()
