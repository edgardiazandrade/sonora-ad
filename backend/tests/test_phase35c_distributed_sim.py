"""Pruebas de integración local Fase 3.5C:
- Concurrencia real entre DOS PROCESOS independientes del SO (multiprocessing spawn + SQLite WAL).
- Fencing tokens monotónicos, heartbeat, expiración, workers zombis y pérdida de lease.
- Ruta HTTP real local con FastAPI TestClient y ciclo de vida lifespan.
- 10 escenarios de recuperación y consistencia.
- Cuotas idempotentes y compatibilidad de credenciales D03.

ADVERTENCIA:
Estas pruebas validan coordinación entre procesos locales sobre SQLite WAL en disco temporal.
NO conectan a Cloudflare R2, PostgreSQL remoto, Render ni Gemini real, y NO demuestran
exclusión distribuida entre instancias independientes de Render.
"""

from __future__ import annotations

import hashlib
import json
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

from fastapi.testclient import TestClient

import server as srv
from src.analyzer import Segment
from src.checkpoint_manager import BlockSpec, GeminiCheckpointManager
from src.durable_storage import (
    DurableJobState,
    DurableJobStore,
    LocalSimulatedObjectStorage,
)
from src.lease_coordinator import (
    FencingTokenMismatchError,
    LeaseError,
    LeaseExpiredError,
    LeaseHeartbeat,
    LeaseLostError,
    SqliteLeaseCoordinator,
)
from src.state_repository import (
    CheckpointReference,
    InvalidStateTransitionError,
    LocalStateRepository,
    StateRepositoryUnavailableError,
)


# ---------------------------------------------------------------------------
# Helpers top-level picklables para procesos independientes (Windows spawn)
# ---------------------------------------------------------------------------

def _make_ad_segment(start_sec: float, end_sec: float, text: str) -> Segment:
    return Segment(
        type="ad",
        start_sec=start_sec,
        end_sec=end_sec,
        speaker_id="AD",
        character_name="Narrador AD",
        voice_profile="narrator_ad",
        text=text,
    )


def _build_process_stack(storage_dir: str, db_path: str, *, ttl_sec: float = 120.0):
    storage = LocalSimulatedObjectStorage(Path(storage_dir))
    job_store = DurableJobStore(storage)
    leases = SqliteLeaseCoordinator(Path(db_path), default_ttl_sec=ttl_sec)
    repo = LocalStateRepository(job_store, leases, db_path_provider=Path(db_path))
    cm = GeminiCheckpointManager(
        storage,
        job_store,
        state_repository=repo,
        lease_coordinator=leases,
        job_lease_ttl_sec=ttl_sec,
    )
    return storage, job_store, leases, repo, cm


def _mp_worker_acquire(db_path: str, job_id: str, worker_id: str, now_ts: float, barrier, out_q) -> None:
    leases = SqliteLeaseCoordinator(Path(db_path), default_ttl_sec=120.0)
    barrier.wait(timeout=15.0)
    res = leases.acquire(job_id, worker_id, ttl_sec=120.0, now_ts=now_ts)
    out_q.put(
        {
            "worker_id": worker_id,
            "pid": os.getpid(),
            "acquired": res.acquired,
            "lease_id": res.lease.lease_id if res.lease else None,
            "fencing_token": res.lease.fencing_token if res.lease else None,
            "rejection_reason": res.rejection_reason,
        }
    )


def _mp_worker_renew_and_hold(
    db_path: str,
    job_id: str,
    worker_id: str,
    t0: float,
    t1: float,
    acquired_evt,
    allow_exit_evt,
    out_q,
) -> None:
    leases = SqliteLeaseCoordinator(Path(db_path), default_ttl_sec=120.0)
    acq = leases.acquire(job_id, worker_id, ttl_sec=120.0, now_ts=t0)
    if not acq.acquired or acq.lease is None:
        out_q.put({"step": "acquire_failed", "reason": acq.rejection_reason})
        acquired_evt.set()
        return
    ren = leases.renew(job_id, worker_id, acq.lease.lease_id, acq.lease.fencing_token, ttl_sec=120.0, now_ts=t1)
    out_q.put(
        {
            "pid": os.getpid(),
            "initial_lease_id": acq.lease.lease_id,
            "initial_token": acq.lease.fencing_token,
            "renewed": ren.acquired,
            "renewed_lease_id": ren.lease.lease_id if ren.lease else None,
            "renewed_token": ren.lease.fencing_token if ren.lease else None,
            "renewed_expires_at": ren.lease.expires_at if ren.lease else None,
        }
    )
    acquired_evt.set()
    allow_exit_evt.wait(timeout=15.0)


def _mp_worker_try_acquire_after_event(db_path: str, job_id: str, worker_id: str, now_ts: float, wait_evt, out_q) -> None:
    wait_evt.wait(timeout=15.0)
    leases = SqliteLeaseCoordinator(Path(db_path), default_ttl_sec=120.0)
    res = leases.acquire(job_id, worker_id, ttl_sec=120.0, now_ts=now_ts)
    out_q.put(
        {
            "worker_id": worker_id,
            "pid": os.getpid(),
            "acquired": res.acquired,
            "lease_id": res.lease.lease_id if res.lease else None,
            "fencing_token": res.lease.fencing_token if res.lease else None,
            "rejection_reason": res.rejection_reason,
        }
    )


def _mp_worker_zombie_attempt(
    storage_dir: str,
    db_path: str,
    job_id: str,
    worker_id: str,
    stale_lease_id: str,
    stale_token: int,
    now_ts: float,
    out_q,
) -> None:
    _, job_store, leases, repo, cm = _build_process_stack(storage_dir, db_path)
    job = repo.get_job(job_id)
    assert job is not None
    spec = BlockSpec(block_index=0, start_sec=0.0, end_sec=240.0)

    cp_rejected = False
    cp_err_type = ""
    try:
        cm.commit_block_result(
            job=job,
            spec=spec,
            model_used="gemini-sim",
            result_json={"segments": [{"type": "ad", "start_sec": 1.0, "end_sec": 3.0, "text": "zombie"}], "summary": "z"},
            params_fingerprint="m=both|ext=0|fps=1|gen=1",
            worker_id=worker_id,
            require_job_lease=True,
            lease_id=stale_lease_id,
            fencing_token=stale_token,
            now_ts=now_ts,
        )
    except (FencingTokenMismatchError, LeaseLostError, LeaseExpiredError) as exc:
        cp_rejected = True
        cp_err_type = type(exc).__name__

    complete_rejected = False
    complete_err_type = ""
    try:
        repo.mark_job_completed(
            job_id,
            manifest_key=job_store.manifest_object_key(job.work_id),
            fencing_token=stale_token,
            worker_id=worker_id,
            lease_id=stale_lease_id,
            now_ts=now_ts,
        )
    except (FencingTokenMismatchError, LeaseLostError, LeaseExpiredError) as exc:
        complete_rejected = True
        complete_err_type = type(exc).__name__

    renew_res = leases.renew(job_id, worker_id, stale_lease_id, stale_token, ttl_sec=120.0, now_ts=now_ts)

    out_q.put(
        {
            "pid": os.getpid(),
            "cp_rejected": cp_rejected,
            "cp_err_type": cp_err_type,
            "complete_rejected": complete_rejected,
            "complete_err_type": complete_err_type,
            "renew_acquired": renew_res.acquired,
            "renew_reason": renew_res.rejection_reason,
        }
    )


def _mp_worker_process_block0_then_crash(
    storage_dir: str,
    db_path: str,
    overlay_dir: str,
    job_id: str,
    worker_id: str,
    now_ts: float,
    out_q,
) -> None:
    storage, job_store, leases, repo, cm = _build_process_stack(storage_dir, db_path, ttl_sec=60.0)
    executed: list[str] = []

    def _chunk_exec(**kwargs):
        tag = kwargs["chunk_tag"]
        executed.append(tag)
        if tag == "02":
            # Simula caída abrupta del proceso A durante el bloque 02 (sin liberar el lease)
            out_q.put({"pid": os.getpid(), "executed": list(executed), "crashed_at": tag})
            out_q.close()
            out_q.join_thread()
            os._exit(0)
        off = float(kwargs["offset"])
        return (
            [_make_ad_segment(off + 1.0, off + 3.0, f"Bloque {tag} por {worker_id}")],
            [f"Resumen {tag}"],
        )

    srv.execute_durable_local_pipeline(
        job_id,
        storage=storage,
        job_store=job_store,
        checkpoint_manager=cm,
        state_repository=repo,
        lease_coordinator=leases,
        chunk_executor=_chunk_exec,
        duration_override=650.0,
        chunk_sec=240.0,
        worker_id=worker_id,
        target_overlay_root=Path(overlay_dir),
        apply_device_alignment=False,
        lease_ttl_sec=60.0,
        clock=lambda: now_ts,
    )


def _mp_worker_recover_and_complete(
    storage_dir: str,
    db_path: str,
    overlay_dir: str,
    job_id: str,
    worker_id: str,
    now_ts: float,
    barrier,
    out_q,
) -> None:
    storage, job_store, leases, repo, cm = _build_process_stack(storage_dir, db_path, ttl_sec=120.0)
    executed: list[str] = []
    events: list[dict[str, Any]] = []

    def _chunk_exec(**kwargs):
        tag = kwargs["chunk_tag"]
        executed.append(tag)
        off = float(kwargs["offset"])
        return (
            [_make_ad_segment(off + 1.0, off + 3.0, f"Bloque {tag} por {worker_id}")],
            [f"Resumen {tag}"],
        )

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
            duration_override=650.0,
            chunk_sec=240.0,
            worker_id=worker_id,
            events_sink=events,
            target_overlay_root=Path(overlay_dir),
            apply_device_alignment=False,
            lease_ttl_sec=120.0,
            clock=lambda: now_ts,
        )
        out_q.put(
            {
                "worker_id": worker_id,
                "pid": os.getpid(),
                "ok": True,
                "state": final_rec.state.value,
                "manifest_key": final_rec.manifest_key,
                "executed": executed,
                "reused_events": [e["block_index"] for e in events if e.get("event") == "CHECKPOINT_REUSED"],
            }
        )
    except Exception as exc:
        out_q.put(
            {
                "worker_id": worker_id,
                "pid": os.getpid(),
                "ok": False,
                "error_type": type(exc).__name__,
                "error": str(exc),
                "executed": executed,
            }
        )


def _mp_worker_run_with_cancel_sync(
    storage_dir: str,
    db_path: str,
    overlay_dir: str,
    job_id: str,
    worker_id: str,
    now_ts: float,
    block0_done_evt,
    cancel_done_evt,
    out_q,
) -> None:
    storage, job_store, leases, repo, cm = _build_process_stack(storage_dir, db_path, ttl_sec=120.0)
    executed: list[str] = []

    def _chunk_exec(**kwargs):
        tag = kwargs["chunk_tag"]
        executed.append(tag)
        off = float(kwargs["offset"])
        if tag == "02":
            block0_done_evt.set()
            cancel_done_evt.wait(timeout=15.0)
        return (
            [_make_ad_segment(off + 1.0, off + 3.0, f"Bloque {tag}")],
            [f"Resumen {tag}"],
        )

    def _is_cancelled() -> bool:
        cur = repo.get_job(job_id)
        return cur is not None and cur.state == DurableJobState.CANCELLED

    try:
        final_rec = srv.execute_durable_local_pipeline(
            job_id,
            storage=storage,
            job_store=job_store,
            checkpoint_manager=cm,
            state_repository=repo,
            lease_coordinator=leases,
            chunk_executor=_chunk_exec,
            duration_override=650.0,
            chunk_sec=240.0,
            worker_id=worker_id,
            target_overlay_root=Path(overlay_dir),
            cancel_check=_is_cancelled,
            apply_device_alignment=False,
            lease_ttl_sec=120.0,
            clock=lambda: now_ts,
        )
        out_q.put({"pid": os.getpid(), "ok": True, "state": final_rec.state.value, "executed": executed})
    except Exception as exc:
        out_q.put({"pid": os.getpid(), "ok": False, "error_type": type(exc).__name__, "error": str(exc), "executed": executed})


def _mp_worker_cancel_after_block0(
    storage_dir: str,
    db_path: str,
    job_id: str,
    owner_id: str,
    block0_done_evt,
    cancel_done_evt,
    out_q,
) -> None:
    block0_done_evt.wait(timeout=15.0)
    _, _, _, repo, _ = _build_process_stack(storage_dir, db_path)
    rec = repo.cancel_job(job_id, owner_id=owner_id)
    out_q.put({"pid": os.getpid(), "cancelled_state": rec.state.value})
    cancel_done_evt.set()


def _mp_worker_manifest_loss(
    storage_dir: str,
    db_path: str,
    overlay_dir: str,
    job_id: str,
    worker_id: str,
    t0: float,
    t_expired: float,
    before_manifest_evt,
    takeover_done_evt,
    out_q,
) -> None:
    storage, job_store, leases, repo, cm = _build_process_stack(storage_dir, db_path, ttl_sec=60.0)
    clock_state = {"now": t0}

    def _chunk_exec(**kwargs):
        off = float(kwargs["offset"])
        return (
            [_make_ad_segment(off + 1.0, off + 3.0, "Manifest de Worker A (obsoleto)")],
            ["Resumen A"],
        )

    def _hook(jid: str, wid: str, lease) -> None:
        clock_state["now"] = t_expired
        before_manifest_evt.set()
        takeover_done_evt.wait(timeout=15.0)

    try:
        srv.execute_durable_local_pipeline(
            job_id,
            storage=storage,
            job_store=job_store,
            checkpoint_manager=cm,
            state_repository=repo,
            lease_coordinator=leases,
            chunk_executor=_chunk_exec,
            duration_override=120.0,
            chunk_sec=240.0,
            worker_id=worker_id,
            target_overlay_root=Path(overlay_dir),
            apply_device_alignment=False,
            lease_ttl_sec=60.0,
            clock=lambda: clock_state["now"],
            before_manifest_commit_hook=_hook,
        )
        out_q.put({"pid": os.getpid(), "lost_detected": False})
    except LeaseError as exc:
        out_q.put({"pid": os.getpid(), "lost_detected": True, "error_type": type(exc).__name__})


def _mp_worker_takeover_and_publish(
    storage_dir: str,
    db_path: str,
    overlay_dir: str,
    job_id: str,
    worker_id: str,
    t_expired: float,
    before_manifest_evt,
    takeover_done_evt,
    out_q,
) -> None:
    before_manifest_evt.wait(timeout=15.0)
    storage, job_store, leases, repo, cm = _build_process_stack(storage_dir, db_path, ttl_sec=120.0)
    # Adquirir lease nuevo (token 2) y señalizar a Worker A para que intente publicar su manifest obsoleto
    # Para verificar que B puede completar y publicar su manifest:
    # 1) B adquiere el lease primero para forzar token 2 mientras A está en el hook
    # 2) B libera o ejecuta su propio pipeline después de que A sea rechazado
    # Mejor aún: B ejecuta directamente `execute_durable_local_pipeline` que adquiere token 2 y publica el manifest de B!
    def _chunk_exec(**kwargs):
        off = float(kwargs["offset"])
        return (
            [_make_ad_segment(off + 1.0, off + 3.0, "Manifest de Worker B (vigente)")],
            ["Resumen B"],
        )

    # Adquirir token 2 inmediatamente vía execute_durable_local_pipeline (reutilizando bloque 0 o completando)
    # Primero confirmamos que token 2 ya fue emitido cuando A despierta:
    acq = repo.acquire_job_lease(job_id, f"{worker_id}-probe", ttl_sec=120.0, now_ts=t_expired)
    assert acq.acquired and acq.lease is not None
    token2 = acq.lease.fencing_token
    takeover_done_evt.set()
    # Dar breve margen para que A despierte y reciba el rechazo mientras el lease de B está activo
    time.sleep(0.35)
    repo.release_job_lease(job_id, f"{worker_id}-probe", acq.lease.lease_id, acq.lease.fencing_token)

    final_rec = srv.execute_durable_local_pipeline(
        job_id,
        storage=storage,
        job_store=job_store,
        checkpoint_manager=cm,
        state_repository=repo,
        lease_coordinator=leases,
        chunk_executor=_chunk_exec,
        duration_override=120.0,
        chunk_sec=240.0,
        worker_id=worker_id,
        target_overlay_root=Path(overlay_dir),
        apply_device_alignment=False,
        lease_ttl_sec=120.0,
        clock=lambda: t_expired + 1.0,
    )
    out_q.put(
        {
            "pid": os.getpid(),
            "probe_token": token2,
            "final_state": final_rec.state.value,
            "manifest_key": final_rec.manifest_key,
        }
    )


def _mp_worker_reconstruct_and_verify(storage_dir: str, db_path: str, job_id: str, out_q) -> None:
    _, _, leases, repo, cm = _build_process_stack(storage_dir, db_path)
    rec = repo.get_job(job_id)
    refs = repo.list_checkpoint_references(job_id)
    valid_cps = cm.load_valid_completed_blocks(job_id, rec.proxy_sha256 if rec else "")
    out_q.put(
        {
            "pid": os.getpid(),
            "state": rec.state.value if rec else None,
            "fencing_token": leases.current_fencing_token(job_id),
            "ref_blocks": [r.block_index for r in refs],
            "valid_blocks": sorted(valid_cps.keys()),
        }
    )


# ---------------------------------------------------------------------------
# Suite 1: Concurrencia real entre dos procesos independientes (Tests A - J)
# ---------------------------------------------------------------------------

class Phase35CTwoProcessConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sonorad_35c_mp_")
        self.root = Path(self._tmp.name)
        self.storage_dir = self.root / "storage"
        self.overlay_dir = self.root / "overlays"
        self.db_path = self.root / "shared_state.sqlite3"
        self.mp_ctx = multiprocessing.get_context("spawn")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_job(self, job_id: str, work_id: str = "local_demo_001", owner_id: str = "cli_demo") -> tuple[str, str]:
        storage, job_store, _, repo, _ = _build_process_stack(str(self.storage_dir), str(self.db_path))
        proxy_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"X" * 4096)
        repo.create_job(
            job_id=job_id,
            work_id=work_id,
            owner_id=owner_id,
            source_kind="local",
            mode="both",
            original_filename="Pelicula.2024.mp4",
            proxy_sha256=hashlib.sha256(proxy_bytes).hexdigest(),
            processing_params={"mode": "both", "extended_ad": False, "general": True, "analysis_fps": 1.0},
        )
        pkey, psha = job_store.save_proxy(job_id, proxy_bytes)
        repo.update_job_state(job_id, DurableJobState.QUEUED)
        return pkey, psha

    def test_A_simultaneous_acquisition_two_processes(self) -> None:
        """TEST A: Dos procesos independientes intentan adquirir el mismo lease simultáneamente."""
        barrier = self.mp_ctx.Barrier(2)
        out_q = self.mp_ctx.Queue()
        t0 = 10_000.0
        p1 = self.mp_ctx.Process(target=_mp_worker_acquire, args=(str(self.db_path), "job_a", "worker-A", t0, barrier, out_q))
        p2 = self.mp_ctx.Process(target=_mp_worker_acquire, args=(str(self.db_path), "job_a", "worker-B", t0, barrier, out_q))
        p1.start()
        p2.start()
        p1.join(timeout=20)
        p2.join(timeout=20)
        self.assertEqual(p1.exitcode, 0)
        self.assertEqual(p2.exitcode, 0)

        results = [out_q.get(timeout=5), out_q.get(timeout=5)]
        self.assertNotEqual(results[0]["pid"], results[1]["pid"])
        winners = [r for r in results if r["acquired"]]
        losers = [r for r in results if not r["acquired"]]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(losers), 1)
        self.assertEqual(winners[0]["fencing_token"], 1)
        self.assertEqual(losers[0]["rejection_reason"], "lease_held_by_other_worker")

    def test_B_legitimate_renewal_blocks_other_process(self) -> None:
        """TEST B: Proceso A renueva antes de expirar conservando token y lease_id; Proceso B es rechazado."""
        acq_evt = self.mp_ctx.Event()
        exit_evt = self.mp_ctx.Event()
        q_a = self.mp_ctx.Queue()
        q_b = self.mp_ctx.Queue()
        p1 = self.mp_ctx.Process(
            target=_mp_worker_renew_and_hold,
            args=(str(self.db_path), "job_b", "worker-A", 20_000.0, 20_030.0, acq_evt, exit_evt, q_a),
        )
        p2 = self.mp_ctx.Process(
            target=_mp_worker_try_acquire_after_event,
            args=(str(self.db_path), "job_b", "worker-B", 20_060.0, acq_evt, q_b),
        )
        p1.start()
        p2.start()
        res_a = q_a.get(timeout=15)
        res_b = q_b.get(timeout=15)
        exit_evt.set()
        p1.join(timeout=15)
        p2.join(timeout=15)

        self.assertNotEqual(res_a["pid"], res_b["pid"])
        self.assertTrue(res_a["renewed"])
        self.assertEqual(res_a["initial_token"], res_a["renewed_token"])
        self.assertEqual(res_a["initial_lease_id"], res_a["renewed_lease_id"])
        self.assertEqual(res_a["renewed_expires_at"], 20_150.0)
        self.assertFalse(res_b["acquired"])
        self.assertEqual(res_b["rejection_reason"], "lease_held_by_other_worker")

    def test_C_expiration_and_monotonic_reacquisition_two_processes(self) -> None:
        """TEST C: Proceso A obtiene token 1; tras expiración, Proceso B adquiere token 2 estrictamente creciente."""
        acq_evt = self.mp_ctx.Event()
        exit_evt = self.mp_ctx.Event()
        q_a = self.mp_ctx.Queue()
        q_b = self.mp_ctx.Queue()
        p1 = self.mp_ctx.Process(
            target=_mp_worker_renew_and_hold,
            args=(str(self.db_path), "job_c", "worker-A", 30_000.0, 30_010.0, acq_evt, exit_evt, q_a),
        )
        p2 = self.mp_ctx.Process(
            target=_mp_worker_try_acquire_after_event,
            args=(str(self.db_path), "job_c", "worker-B", 30_200.0, acq_evt, q_b),
        )
        p1.start()
        p2.start()
        res_a = q_a.get(timeout=15)
        res_b = q_b.get(timeout=15)
        exit_evt.set()
        p1.join(timeout=15)
        p2.join(timeout=15)

        self.assertEqual(res_a["initial_token"], 1)
        self.assertTrue(res_b["acquired"])
        self.assertEqual(res_b["fencing_token"], 2)
        self.assertGreater(res_b["fencing_token"], res_a["initial_token"])
        self.assertNotEqual(res_b["lease_id"], res_a["initial_lease_id"])

    def test_D_and_I_zombie_worker_rejected_for_checkpoint_complete_and_renew(self) -> None:
        """TESTS D e I: Worker A (token 1) pierde lease; Worker B toma token 2; A es rechazado al confirmar, completar y renovar."""
        self._seed_job("job_d")
        _, _, leases, repo, cm = _build_process_stack(str(self.storage_dir), str(self.db_path))

        acq_a = repo.acquire_job_lease("job_d", "worker-A", ttl_sec=60.0, now_ts=40_000.0)
        self.assertTrue(acq_a.acquired and acq_a.lease is not None)
        assert acq_a.lease is not None
        self.assertEqual(acq_a.lease.fencing_token, 1)

        # Expira A y adquiere B con token 2
        acq_b = repo.acquire_job_lease("job_d", "worker-B", ttl_sec=120.0, now_ts=40_100.0)
        self.assertTrue(acq_b.acquired and acq_b.lease is not None)
        assert acq_b.lease is not None
        self.assertEqual(acq_b.lease.fencing_token, 2)

        # B registra checkpoint bloque 0 válidamente
        repo.update_job_state(
            "job_d",
            DurableJobState.ANALYZING,
            fencing_token=acq_b.lease.fencing_token,
            worker_id="worker-B",
            lease_id=acq_b.lease.lease_id,
            now_ts=40_105.0,
        )
        job = repo.get_job("job_d")
        assert job is not None
        cm.commit_block_result(
            job=job,
            spec=BlockSpec(block_index=0, start_sec=0.0, end_sec=240.0),
            model_used="gemini-sim",
            result_json={"segments": [{"type": "ad", "start_sec": 1.0, "end_sec": 2.0, "text": "valido B"}], "summary": "B"},
            params_fingerprint="m=both|ext=0|fps=1|gen=1",
            worker_id="worker-B",
            require_job_lease=True,
            lease_id=acq_b.lease.lease_id,
            fencing_token=acq_b.lease.fencing_token,
            now_ts=40_105.0,
        )

        # Proceso independiente A (zombie) intenta escribir checkpoint, marcar COMPLETED y renovar
        out_q = self.mp_ctx.Queue()
        p_zombie = self.mp_ctx.Process(
            target=_mp_worker_zombie_attempt,
            args=(str(self.storage_dir), str(self.db_path), "job_d", "worker-A", acq_a.lease.lease_id, 1, 40_110.0, out_q),
        )
        p_zombie.start()
        p_zombie.join(timeout=20)
        self.assertEqual(p_zombie.exitcode, 0)
        res = out_q.get(timeout=5)

        self.assertNotEqual(res["pid"], os.getpid())
        self.assertTrue(res["cp_rejected"])
        self.assertTrue(res["complete_rejected"])
        self.assertFalse(res["renew_acquired"])
        self.assertIn(res["renew_reason"], ("worker_id_mismatch", "fencing_token_mismatch", "lease_id_mismatch"))

        # Verificar que estado y checkpoint de B permanecen intactos
        refs = repo.list_checkpoint_references("job_d")
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0].fencing_token, 2)
        cur_job = repo.get_job("job_d")
        assert cur_job is not None
        self.assertEqual(cur_job.state, DurableJobState.BLOCK_COMPLETED)

    def test_E_crash_recovery_reuses_block0_in_second_process(self) -> None:
        """TEST E: Proceso A confirma bloque 01 y cae en bloque 02; Proceso B recupera reutilizando bloque 01."""
        self._seed_job("job_e", work_id="local_e_001")
        q_a = self.mp_ctx.Queue()
        p_a = self.mp_ctx.Process(
            target=_mp_worker_process_block0_then_crash,
            args=(str(self.storage_dir), str(self.db_path), str(self.overlay_dir), "job_e", "worker-A", 50_000.0, q_a),
        )
        p_a.start()
        p_a.join(timeout=20)
        res_a = q_a.get(timeout=5)
        self.assertEqual(res_a["crashed_at"], "02")
        self.assertIn("01", res_a["executed"])

        # Lease de A expiró (t=50_120 > 50_060); Proceso B recupera
        q_b = self.mp_ctx.Queue()
        p_b = self.mp_ctx.Process(
            target=_mp_worker_recover_and_complete,
            args=(str(self.storage_dir), str(self.db_path), str(self.overlay_dir), "job_e", "worker-B", 50_120.0, None, q_b),
        )
        p_b.start()
        p_b.join(timeout=20)
        self.assertEqual(p_b.exitcode, 0)
        res_b = q_b.get(timeout=5)

        self.assertNotEqual(res_a["pid"], res_b["pid"])
        self.assertTrue(res_b["ok"])
        self.assertEqual(res_b["state"], DurableJobState.COMPLETED.value)
        self.assertIn(0, res_b["reused_events"])
        self.assertNotIn("01", res_b["executed"])
        self.assertIn("02", res_b["executed"])
        self.assertIsNotNone(res_b["manifest_key"])

    def test_F_double_recovery_only_one_process_executes(self) -> None:
        """TEST F: Dos procesos detectan el mismo trabajo RECOVERABLE; solo uno adquiere lease y ejecuta."""
        self._seed_job("job_f", work_id="local_f_001")
        _, _, _, repo, _ = _build_process_stack(str(self.storage_dir), str(self.db_path))
        repo.mark_job_recoverable("job_f", progress_message="Listo para doble recuperación.")

        barrier = self.mp_ctx.Barrier(2)
        out_q = self.mp_ctx.Queue()
        p1 = self.mp_ctx.Process(
            target=_mp_worker_recover_and_complete,
            args=(str(self.storage_dir), str(self.db_path), str(self.overlay_dir), "job_f", "rec-A", 60_000.0, barrier, out_q),
        )
        p2 = self.mp_ctx.Process(
            target=_mp_worker_recover_and_complete,
            args=(str(self.storage_dir), str(self.db_path), str(self.overlay_dir), "job_f", "rec-B", 60_000.0, barrier, out_q),
        )
        p1.start()
        p2.start()
        p1.join(timeout=25)
        p2.join(timeout=25)
        self.assertEqual(p1.exitcode, 0)
        self.assertEqual(p2.exitcode, 0)

        results = [out_q.get(timeout=5), out_q.get(timeout=5)]
        executed_workers = [r for r in results if len(r["executed"]) > 0]
        self.assertEqual(len(executed_workers), 1, f"Solo un proceso debe ejecutar bloques: {results}")
        self.assertEqual(executed_workers[0]["state"], DurableJobState.COMPLETED.value)

    def test_G_concurrent_cancellation_stops_worker_and_preserves_checkpoints(self) -> None:
        """TEST G: Cancelación concurrente desde otro proceso detiene al worker, impide COMPLETED y conserva checkpoints."""
        self._seed_job("job_g", work_id="local_g_001", owner_id="cli_g")
        b0_evt = self.mp_ctx.Event()
        cancel_evt = self.mp_ctx.Event()
        q_w = self.mp_ctx.Queue()
        q_c = self.mp_ctx.Queue()

        p_w = self.mp_ctx.Process(
            target=_mp_worker_run_with_cancel_sync,
            args=(str(self.storage_dir), str(self.db_path), str(self.overlay_dir), "job_g", "worker-G", 70_000.0, b0_evt, cancel_evt, q_w),
        )
        p_c = self.mp_ctx.Process(
            target=_mp_worker_cancel_after_block0,
            args=(str(self.storage_dir), str(self.db_path), "job_g", "cli_g", b0_evt, cancel_evt, q_c),
        )
        p_w.start()
        p_c.start()
        p_w.join(timeout=20)
        p_c.join(timeout=20)
        self.assertEqual(p_w.exitcode, 0)
        self.assertEqual(p_c.exitcode, 0)

        res_w = q_w.get(timeout=5)
        res_c = q_c.get(timeout=5)
        self.assertEqual(res_c["cancelled_state"], DurableJobState.CANCELLED.value)
        self.assertEqual(res_w["state"], DurableJobState.CANCELLED.value)

        # Verificar que el checkpoint válido del bloque 0 NO fue eliminado por la cancelación
        _, _, _, repo, cm = _build_process_stack(str(self.storage_dir), str(self.db_path))
        cur = repo.get_job("job_g")
        assert cur is not None
        self.assertEqual(cur.state, DurableJobState.CANCELLED)
        valid_cps = cm.load_valid_completed_blocks("job_g", cur.proxy_sha256)
        self.assertIn(0, valid_cps)

    def test_H_lease_loss_during_manifest_commit_prevents_stale_publish(self) -> None:
        """TEST H: Worker A pierde lease justo antes de confirmar manifest; B toma control y publica resultado final."""
        self._seed_job("job_h", work_id="local_h_001")
        before_evt = self.mp_ctx.Event()
        takeover_evt = self.mp_ctx.Event()
        q_a = self.mp_ctx.Queue()
        q_b = self.mp_ctx.Queue()

        p_a = self.mp_ctx.Process(
            target=_mp_worker_manifest_loss,
            args=(str(self.storage_dir), str(self.db_path), str(self.overlay_dir), "job_h", "worker-A", 80_000.0, 80_200.0, before_evt, takeover_evt, q_a),
        )
        p_b = self.mp_ctx.Process(
            target=_mp_worker_takeover_and_publish,
            args=(str(self.storage_dir), str(self.db_path), str(self.overlay_dir), "job_h", "worker-B", 80_200.0, before_evt, takeover_evt, q_b),
        )
        p_a.start()
        p_b.start()
        p_a.join(timeout=25)
        p_b.join(timeout=25)
        self.assertEqual(p_a.exitcode, 0)
        self.assertEqual(p_b.exitcode, 0)

        res_a = q_a.get(timeout=5)
        res_b = q_b.get(timeout=5)
        self.assertTrue(res_a["lost_detected"])
        self.assertIn(res_a["error_type"], ("FencingTokenMismatchError", "LeaseExpiredError", "LeaseLostError"))
        self.assertEqual(res_b["probe_token"], 2)
        self.assertEqual(res_b["final_state"], DurableJobState.COMPLETED.value)
        self.assertIsNotNone(res_b["manifest_key"])

    def test_J_reconstruct_components_in_fresh_process_keeps_consistent_state(self) -> None:
        """TEST J: Reconstruir componentes desde cero en un proceso nuevo conserva coherencia de lease, checkpoints y estado."""
        self._seed_job("job_j", work_id="local_j_001")
        _, _, _, repo, cm = _build_process_stack(str(self.storage_dir), str(self.db_path))
        acq = repo.acquire_job_lease("job_j", "worker-J", ttl_sec=120.0, now_ts=90_000.0)
        assert acq.lease is not None
        repo.update_job_state(
            "job_j",
            DurableJobState.ANALYZING,
            fencing_token=acq.lease.fencing_token,
            worker_id="worker-J",
            lease_id=acq.lease.lease_id,
            now_ts=90_001.0,
        )
        job = repo.get_job("job_j")
        assert job is not None
        cm.commit_block_result(
            job=job,
            spec=BlockSpec(block_index=0, start_sec=0.0, end_sec=240.0),
            model_used="gemini-sim",
            result_json={"segments": [{"type": "ad", "start_sec": 1.0, "end_sec": 3.0, "text": "consistente"}], "summary": "ok"},
            params_fingerprint="m=both|ext=0|fps=1|gen=1",
            worker_id="worker-J",
            require_job_lease=True,
            lease_id=acq.lease.lease_id,
            fencing_token=acq.lease.fencing_token,
            now_ts=90_002.0,
        )

        out_q = self.mp_ctx.Queue()
        p = self.mp_ctx.Process(
            target=_mp_worker_reconstruct_and_verify,
            args=(str(self.storage_dir), str(self.db_path), "job_j", out_q),
        )
        p.start()
        p.join(timeout=15)
        self.assertEqual(p.exitcode, 0)
        res = out_q.get(timeout=5)
        self.assertEqual(res["state"], DurableJobState.BLOCK_COMPLETED.value)
        self.assertEqual(res["fencing_token"], 1)
        self.assertEqual(res["ref_blocks"], [0])
        self.assertEqual(res["valid_blocks"], [0])


# ---------------------------------------------------------------------------
# Suite 2: Integración HTTP real local + 10 escenarios de recuperación + Cuotas/D03
# ---------------------------------------------------------------------------

class Phase35CHttpRecoveryAndQuotaTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sonorad_35c_http_", ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.storage_dir = self.root / "durable_store"
        self.cache_dir = self.root / "cache_overlays"
        self.work_dir = self.root / "work_jobs"
        self.db_path = self.root / "state.sqlite3"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir.mkdir(parents=True, exist_ok=True)

        self._orig_env_db = os.environ.get("SONORA_STATE_DB")
        os.environ["SONORA_STATE_DB"] = str(self.db_path)

        self.storage = LocalSimulatedObjectStorage(self.storage_dir)
        self.job_store = DurableJobStore(self.storage)
        self.leases = SqliteLeaseCoordinator(self.db_path, default_ttl_sec=120.0)
        self.repo = LocalStateRepository(self.job_store, self.leases, db_path_provider=self.db_path)
        self.cm = GeminiCheckpointManager(
            self.storage,
            self.job_store,
            state_repository=self.repo,
            lease_coordinator=self.leases,
            job_lease_ttl_sec=120.0,
        )

    def tearDown(self) -> None:
        if self._orig_env_db is None:
            os.environ.pop("SONORA_STATE_DB", None)
        else:
            os.environ["SONORA_STATE_DB"] = self._orig_env_db
        self._tmp.cleanup()

    def _register_test_client(self, client: TestClient) -> dict[str, str]:
        resp = client.post("/auth/register")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        return {
            "X-Client-Id": data["client_id"],
            "Authorization": f"Bearer {data['client_secret']}",
        }

    def test_http_upload_full_contract_and_lifespan_recovery(self) -> None:
        """Componente F: Ruta HTTP real POST /jobs/upload -> StateRepository -> LeaseCoordinator -> Checkpoints -> COMPLETED y recuperación vía lifespan."""
        gemini_calls: list[str] = []

        def _fake_chunk_exec(**kwargs):
            tag = kwargs["chunk_tag"]
            gemini_calls.append(tag)
            off = float(kwargs["offset"])
            return (
                [_make_ad_segment(off + 1.0, off + 3.0, f"Narración bloque {tag}")],
                [f"Resumen bloque {tag}"],
            )

        mp4_payload = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"A" * 4096)

        with (
            patch.object(srv, "_DURABLE_STORAGE", self.storage),
            patch.object(srv, "_DURABLE_JOB_STORE", self.job_store),
            patch.object(srv, "_LEASE_COORDINATOR", self.leases),
            patch.object(srv, "_STATE_REPOSITORY", self.repo),
            patch.object(srv, "_CHECKPOINT_MANAGER", self.cm),
            patch.object(srv, "CACHE_ROOT", self.cache_dir),
            patch.object(srv, "JOBS_WORK_ROOT", self.work_dir),
            patch.object(srv, "_LOCAL_CHUNK_EXECUTOR_OVERRIDE", _fake_chunk_exec),
            patch.object(srv, "_LOCAL_DURATION_OVERRIDE", 120.0),
            patch.object(srv, "_JOBS", {}),
            patch.object(srv, "_ENQUEUED_DURABLE_JOBS", set()),
            patch.object(srv, "_CANCELLED_JOBS", set()),
            patch.object(srv, "_STARTUP_COMPLETED", False),
        ):
            with TestClient(srv.app) as client:
                headers = self._register_test_client(client)
                up = client.post(
                    "/jobs/upload?mode=both&extended_ad=false",
                    headers={
                        **headers,
                        "Content-Type": "video/mp4",
                        "X-Filename": "Ejemplo_proxy_480p.mp4",
                    },
                    content=mp4_payload,
                )
                self.assertEqual(up.status_code, 200, up.text)
                job_view = up.json()
                job_id = job_view["job_id"]
                video_id = job_view["video_id"]

                # Esperar a que el worker termine
                final_view = None
                for _ in range(80):
                    st_resp = client.get(f"/jobs/{job_id}", headers=headers)
                    self.assertEqual(st_resp.status_code, 200)
                    final_view = st_resp.json()
                    if final_view["status"] in ("completed", "failed", "cancelled"):
                        break
                    time.sleep(0.05)

                assert final_view is not None
                self.assertEqual(final_view["status"], "completed", final_view)
                self.assertEqual(final_view["progress_percent"], 100)
                # Verificar contratos autoritativos usados
                self.assertGreaterEqual(self.leases.current_fencing_token(job_id), 1)
                refs = self.repo.list_checkpoint_references(job_id)
                self.assertGreaterEqual(len(refs), 1)
                self.assertEqual(refs[0].fencing_token, 1)

                # Verificar contrato Android GET /tracks/youtube/{video_id}
                tracks = client.get(f"/tracks/youtube/{video_id}", headers=headers)
                self.assertEqual(tracks.status_code, 200, tracks.text)
                track_payload = tracks.json()
                self.assertEqual(track_payload["video_id"], video_id)
                self.assertIn("segments", track_payload["manifest"])

                # Ahora sembrar un trabajo RECOVERABLE con bloque 0 ya guardado y reiniciar vía FastAPI lifespan
                rec_job_id = "job_lifespan_rec_01"
                rec_work_id = "local_lifespan_rec_01"
                proxy2 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"B" * 4096)
                owner_id = headers["X-Client-Id"]
                self.repo.create_job(
                    job_id=rec_job_id,
                    work_id=rec_work_id,
                    owner_id=owner_id,
                    source_kind="local",
                    mode="both",
                    original_filename="Recuperable.mp4",
                    proxy_sha256=hashlib.sha256(proxy2).hexdigest(),
                    processing_params={"mode": "both", "extended_ad": False, "general": True, "analysis_fps": 1.0},
                )
                self.job_store.save_proxy(rec_job_id, proxy2)
                acq_pre = self.repo.acquire_job_lease(rec_job_id, "old-worker", ttl_sec=5.0)
                assert acq_pre.lease is not None
                self.repo.update_job_state(
                    rec_job_id,
                    DurableJobState.ANALYZING,
                    fencing_token=acq_pre.lease.fencing_token,
                    worker_id="old-worker",
                    lease_id=acq_pre.lease.lease_id,
                )
                rec_pre = self.repo.get_job(rec_job_id)
                assert rec_pre is not None
                self.cm.commit_block_result(
                    job=rec_pre,
                    spec=BlockSpec(block_index=0, start_sec=0.0, end_sec=240.0),
                    model_used="gemini-sim",
                    result_json={"segments": [_make_ad_segment(1.0, 2.0, "pre").model_dump()], "summary": "pre"},
                    params_fingerprint="m=both|ext=0|fps=1|gen=1",
                    worker_id="old-worker",
                    require_job_lease=True,
                    lease_id=acq_pre.lease.lease_id,
                    fencing_token=acq_pre.lease.fencing_token,
                )
                # Simular que old-worker dejó de existir antes del reinicio del servidor
                self.repo.release_job_lease(
                    rec_job_id,
                    "old-worker",
                    acq_pre.lease.lease_id,
                    acq_pre.lease.fencing_token,
                )

            # Reconstrucción de servidor vía FastAPI lifespan (duración 500s -> 2 bloques; bloque 0 debe reutilizarse)
            gemini_calls.clear()
            with (
                patch.object(srv, "_LOCAL_DURATION_OVERRIDE", 500.0),
                patch.object(srv, "_STARTUP_COMPLETED", False),
                patch.object(srv, "_JOBS", {}),
                patch.object(srv, "_ENQUEUED_DURABLE_JOBS", set()),
            ):
                with TestClient(srv.app) as client2:
                    final_rec_view = None
                    for _ in range(100):
                        r = client2.get(f"/jobs/{rec_job_id}", headers=headers)
                        if r.status_code == 200:
                            final_rec_view = r.json()
                            if final_rec_view["status"] in ("completed", "failed", "cancelled"):
                                break
                        time.sleep(0.05)
                    assert final_rec_view is not None
                    self.assertEqual(final_rec_view["status"], "completed", final_rec_view)
                    self.assertNotIn("01", gemini_calls)
                    self.assertIn("02", gemini_calls)

    def test_10_recovery_and_consistency_scenarios(self) -> None:
        """Componente G: Verifica los 10 escenarios obligatorios de recuperación y consistencia."""
        proxy_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"R" * 2048)

        def _make_job(jid: str, wid: str, state: DurableJobState, *, with_proxy: bool = True, corrupt_proxy: bool = False):
            unique_proxy = proxy_bytes + jid.encode("utf-8")
            self.repo.create_job(
                job_id=jid,
                work_id=wid,
                owner_id="cli_rec",
                source_kind="local",
                mode="both",
                original_filename=f"{jid}.mp4",
                proxy_sha256=hashlib.sha256(unique_proxy).hexdigest(),
                processing_params={"mode": "both", "extended_ad": False, "general": True, "analysis_fps": 1.0},
            )
            if with_proxy:
                pkey, _ = self.job_store.save_proxy(jid, unique_proxy)
                if corrupt_proxy:
                    self.storage.put_bytes(pkey, b"corrupted-proxy-bytes")
            if state != DurableJobState.UPLOADED:
                self.job_store.transition_state(jid, state)

        t_now = 100_000.0
        # 1. QUEUED sin lease -> encolado
        _make_job("rec_01_queued", "w01", DurableJobState.QUEUED)
        # 2. RUNNING (ANALYZING) con lease vigente -> omitido (active_lease_skipped)
        _make_job("rec_02_running_valid", "w02", DurableJobState.ANALYZING)
        self.leases.acquire("rec_02_running_valid", "other-alive", ttl_sec=120.0, now_ts=t_now - 10.0)
        # 3. RUNNING (ANALYZING) con lease expirado -> pasa a RECOVERABLE y se encola
        _make_job("rec_03_running_expired", "w03", DurableJobState.ANALYZING)
        self.leases.acquire("rec_03_running_expired", "dead-worker", ttl_sec=60.0, now_ts=t_now - 200.0)
        # 4. RECOVERABLE con checkpoints válidos -> encolado
        _make_job("rec_04_recoverable", "w04", DurableJobState.RECOVERABLE)
        # 5. COMPLETED con manifest válido -> completed_skipped
        _make_job("rec_05_completed_ok", "w05", DurableJobState.GENERATING_MANIFEST)
        mkey5 = self.job_store.manifest_object_key("w05")
        self.storage.put_json(mkey5, {"video_id": "w05", "segments": []})
        self.job_store.transition_state("rec_05_completed_ok", DurableJobState.COMPLETED, manifest_key=mkey5)
        # 6. COMPLETED sin manifest -> inconsistent (no transición ilegal)
        _make_job("rec_06_completed_no_manifest", "w06", DurableJobState.GENERATING_MANIFEST)
        self.job_store.transition_state("rec_06_completed_no_manifest", DurableJobState.COMPLETED, manifest_key="manifests/w06/missing.json")
        # 7. CANCELLED -> cancelled_skipped
        _make_job("rec_07_cancelled", "w07", DurableJobState.CANCELLED)
        # 8. Trabajo con checkpoint corrupto -> recuperable; checkpoint corrupto rechazado sin romper carga
        _make_job("rec_08_corrupt_cp", "w08", DurableJobState.RECOVERABLE)
        self.storage.put_bytes("jobs/rec_08_corrupt_cp/blocks/bad_block.json", b"{not valid json!!!")
        # 9. Trabajo con proxy SHA incorrecto -> marked_failed
        _make_job("rec_09_bad_sha", "w09", DurableJobState.RECOVERABLE, corrupt_proxy=True)
        # 10. Trabajo cuyo lease pertenece a otro worker -> active_lease_skipped
        _make_job("rec_10_other_lease", "w10", DurableJobState.RECOVERABLE)
        self.leases.acquire("rec_10_other_lease", "worker-remote", ttl_sec=120.0, now_ts=t_now - 5.0)

        with (
            patch.object(srv, "_DURABLE_STORAGE", self.storage),
            patch.object(srv, "_DURABLE_JOB_STORE", self.job_store),
            patch.object(srv, "_LEASE_COORDINATOR", self.leases),
            patch.object(srv, "_STATE_REPOSITORY", self.repo),
            patch.object(srv, "_CHECKPOINT_MANAGER", self.cm),
            patch.object(srv, "_JOBS", {}),
            patch.object(srv, "_ENQUEUED_DURABLE_JOBS", set()),
            patch.object(srv._EXECUTOR, "submit", return_value=None),
        ):
            summary = srv.recover_and_enqueue_durable_jobs(enqueue=True, now_ts=t_now)

        self.assertIn("rec_01_queued", summary["enqueued"])
        self.assertIn("rec_02_running_valid", summary["active_lease_skipped"])
        self.assertIn("rec_03_running_expired", summary["enqueued"])
        self.assertIn("rec_04_recoverable", summary["enqueued"])
        self.assertIn("rec_05_completed_ok", summary["completed_skipped"])
        self.assertIn("rec_06_completed_no_manifest", summary["inconsistent"])
        self.assertIn("rec_07_cancelled", summary["cancelled_skipped"])
        self.assertIn("rec_08_corrupt_cp", summary["enqueued"])
        self.assertIn("rec_09_bad_sha", summary["marked_failed"])
        self.assertIn("rec_10_other_lease", summary["active_lease_skipped"])

        # Confirmar que checkpoint corrupto en rec_08 es rechazado sin excepción y no bloquea
        rec8 = self.repo.get_job("rec_08_corrupt_cp")
        assert rec8 is not None
        events: list[dict[str, Any]] = []
        valid8 = self.cm.load_valid_completed_blocks("rec_08_corrupt_cp", rec8.proxy_sha256, events_sink=events)
        self.assertEqual(valid8, {})
        self.assertTrue(any(e.get("event") == "CHECKPOINT_REJECTED" for e in events))

    def test_component_h_idempotent_quotas_release_on_lease_loss_and_d03_auth(self) -> None:
        """Componente H: Cuotas idempotentes, liberación tras pérdida de lease y compatibilidad D03."""
        # Reserva idempotente con misma idempotency_key (recuperación no duplica reserva)
        r1 = self.repo.reserve_quota("2026-12-31", "server", 5_000, idempotency_key="job_q1:block0")
        r2 = self.repo.reserve_quota("2026-12-31", "server", 5_000, idempotency_key="job_q1:block0")
        self.assertEqual(r1.reservation_id, r2.reservation_id)
        q_mid = self.repo.get_quota("2026-12-31", "server")
        self.assertEqual(q_mid.reserved_tokens, 5_000)

        # Liberación cuando worker pierde lease antes de consumir recursos
        self.assertTrue(self.repo.release_quota(r1.reservation_id))
        q_after = self.repo.get_quota("2026-12-31", "server")
        self.assertEqual(q_after.reserved_tokens, 0)
        self.assertEqual(q_after.total_tokens, 0)

        # Credenciales D03 persistidas en SQLite compartido, sin secreto en claro y revocación funcional
        secret = "sec_super_privado_35c"
        cred = self.repo.register_client(client_id="cli_35c", client_secret=secret)
        self.assertNotIn(secret, repr(cred))
        self.assertTrue(self.repo.verify_client_credentials("cli_35c", secret))
        self.assertTrue(self.repo.revoke_client("cli_35c"))
        self.assertFalse(self.repo.verify_client_credentials("cli_35c", secret))

        # Simular pérdida de acceso a BD: lanza StateRepositoryUnavailableError y NO genera client_id nuevo
        bad_repo = LocalStateRepository(self.job_store, self.leases, db_path_provider=self.root / "nonexistent_dir_as_file")
        (self.root / "nonexistent_dir_as_file").mkdir(exist_ok=True)
        with self.assertRaises(StateRepositoryUnavailableError):
            bad_repo.verify_client_credentials("cli_35c", secret)

    def test_orphan_physical_checkpoint_file_ignored_by_state_repository(self) -> None:
        """Componente C: Un archivo físico huérfano escrito por un worker antiguo nunca se convierte en checkpoint válido."""
        proxy_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"O" * 1024)
        psha = hashlib.sha256(proxy_bytes).hexdigest()
        self.repo.create_job(
            job_id="job_orphan",
            work_id="w_orphan",
            owner_id="cli_o",
            proxy_sha256=psha,
        )
        self.job_store.save_proxy("job_orphan", proxy_bytes)

        # Worker antiguo escribe físicamente un objeto con fencing_token=1 sin registro autoritativo
        orphan_key = self.cm.block_object_key("job_orphan", "orphan_b0", fencing_token=1)
        self.storage.put_json(
            orphan_key,
            {
                "block_id": "orphan_b0",
                "job_id": "job_orphan",
                "work_id": "w_orphan",
                "proxy_sha256": psha,
                "params_fingerprint": "m=both|ext=0|fps=1|gen=1",
                "block_index": 0,
                "start_sec": 0.0,
                "end_sec": 240.0,
                "model_used": "gemini-sim",
                "validation_status": "VALID",
                "result_json": {"segments": [{"type": "ad", "start_sec": 1.0, "end_sec": 2.0, "text": "huérfano"}]},
                "fencing_token": 1,
            },
        )
        events: list[dict[str, Any]] = []
        valid = self.cm.load_valid_completed_blocks("job_orphan", psha, "m=both|ext=0|fps=1|gen=1", events_sink=events)
        self.assertEqual(valid, {})
        self.assertTrue(any(e.get("reason") == "orphan_unregistered_checkpoint" for e in events))


if __name__ == "__main__":
    unittest.main()
