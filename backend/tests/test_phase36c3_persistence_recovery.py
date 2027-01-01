"""Pruebas de Persistencia Definitiva y Recuperación sin Consumo Duplicado — Fase 3.6C.3.

Valida los 8 escenarios obligatorios (A–H) contra PostgreSQL 16.16 REAL usando Gemini simulado
(0 tokens reales, conteo exacto de llamadas y tokens simulados) y procesos Python independientes
(`multiprocessing.get_context("spawn")`) para D, E, F y H.

Requiere: `SONORA_POSTGRES_RUN_REAL_TESTS=1` y `SONORA_POSTGRES_TEST_DSN`.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import multiprocessing
import os
import shutil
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

from src.analyzer import EpisodeScript, Segment
from src.checkpoint_manager import GeminiCheckpointManager
from src.durable_storage import (
    DurableJobState,
    DurableJobStore,
    LocalSimulatedObjectStorage,
)
from src.gemini_quota import (
    GeminiQuotaLimitError,
    check_gemini_quota_before_call,
    get_daily_gemini_usage,
    record_gemini_usage,
    set_quota_state_repository,
)
from src.postgres_lease_coordinator import PostgresLeaseCoordinator
from src.postgres_state_repository import PostgresConfig, PostgresStateRepository

VISUAL_TOKENS_PER_BLOCK = 29_000
POLISH_TOKENS = 14_000
BLOCK_DURATION_SEC = 240.0
SIX_BLOCK_DURATION_SEC = 1440.0  # 24 min -> 6 bloques de 4 min exactos


def _real_pg_enabled() -> bool:
    if (os.getenv("SONORA_POSTGRES_RUN_REAL_TESTS") or "").strip() != "1":
        return False
    dsn = (os.getenv("SONORA_POSTGRES_TEST_DSN") or "").strip()
    has_driver = bool(importlib.util.find_spec("psycopg") or importlib.util.find_spec("psycopg2"))
    return bool(dsn and has_driver)


def _test_dsn() -> str:
    return (os.getenv("SONORA_POSTGRES_TEST_DSN") or "").strip()


def _test_pepper() -> str:
    return (os.getenv("SONORA_CREDENTIAL_PEPPER") or "local-validation-pepper-36c3").strip()


def _make_proxy_bytes(tag: str) -> bytes:
    return b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + tag.encode("utf-8") + (b"A" * 4096)


def _make_seg(start_sec: float, end_sec: float, text: str, seg_type: str = "ad") -> Segment:
    return Segment(
        type=seg_type,  # type: ignore[arg-type]
        start_sec=round(start_sec, 2),
        end_sec=round(end_sec, 2),
        speaker_id="AD" if seg_type == "ad" else "CHAR_01",
        character_name="Narrador AD" if seg_type == "ad" else "Koharu",
        voice_profile="narrator_ad" if seg_type == "ad" else "female_young",
        text=text,
    )


def _build_pg_stack(storage_dir: str, dsn: str, pepper: str, *, ttl_sec: float = 120.0):
    storage = LocalSimulatedObjectStorage(Path(storage_dir))
    job_store = DurableJobStore(storage)
    cfg = PostgresConfig(dsn=dsn, credential_pepper=pepper)
    leases = PostgresLeaseCoordinator(cfg, default_ttl_sec=ttl_sec)
    repo = PostgresStateRepository(cfg, lease_coordinator=leases)
    cm = GeminiCheckpointManager(storage, job_store, state_repository=repo, lease_coordinator=leases)
    return storage, job_store, leases, repo, cm


def _mp_worker_d_recover_and_complete(
    storage_dir: str,
    cache_dir: str,
    work_dir: str,
    sqlite_path: str,
    dsn: str,
    pepper: str,
    job_id: str,
    out_q: Any,
) -> None:
    os.environ["SONORA_STATE_BACKEND"] = "postgres"
    os.environ["SONORA_POSTGRES_DSN"] = dsn
    os.environ["SONORA_CREDENTIAL_PEPPER"] = pepper
    os.environ["SONORA_STATE_DB"] = sqlite_path

    import server as srv
    from fastapi.testclient import TestClient

    storage, job_store, leases, repo, cm = _build_pg_stack(storage_dir, dsn, pepper)
    executed_blocks: list[int] = []
    polish_calls = 0

    def _chunk_exec(**kwargs: Any):
        idx = int(kwargs["chunk_tag"]) - 1
        offset = float(kwargs["offset"])
        executed_blocks.append(idx)
        return (
            [_make_seg(offset + 5.0, offset + 9.0, f"Bloque {idx + 1} recuperado.")],
            [f"Resumen bloque {idx + 1}."],
        )

    def _polish_exec(**kwargs: Any):
        nonlocal polish_calls
        polish_calls += 1
        sc: EpisodeScript = kwargs["script"]
        segs = [s.model_copy(update={"text": f"{s.text} (es-MX)"}) for s in sc.segments]
        return EpisodeScript(summary=sc.summary, segments=segs)

    try:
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
            patch.object(srv, "_LOCAL_POLISH_EXECUTOR_OVERRIDE", _polish_exec),
            patch.object(srv, "_LOCAL_DURATION_OVERRIDE", SIX_BLOCK_DURATION_SEC),
            patch.object(srv, "_JOBS", {}),
            patch.object(srv, "_ENQUEUED_DURABLE_JOBS", set()),
            patch.object(srv, "_STARTUP_COMPLETED", False),
        ):
            with TestClient(srv.app):
                deadline = time.time() + 15.0
                while time.time() < deadline:
                    cur = repo.get_job(job_id)
                    if cur is not None and cur.state == DurableJobState.COMPLETED:
                        break
                    time.sleep(0.1)
                final = repo.get_job(job_id)
                out_q.put(
                    {
                        "pid": os.getpid(),
                        "state": final.state.value if final else None,
                        "executed_blocks": executed_blocks,
                        "polish_calls": polish_calls,
                        "manifest_exists": bool(final and final.manifest_key and storage.exists(final.manifest_key)),
                        "proxy_exists": bool(final and final.proxy_key and storage.exists(final.proxy_key)),
                    }
                )
    finally:
        repo.close()
        leases.close()


def _mp_worker_e_retry_auth_after_restart(
    storage_dir: str,
    cache_dir: str,
    work_dir: str,
    sqlite_path: str,
    dsn: str,
    pepper: str,
    client_id: str,
    client_secret: str,
    proxy_bytes: bytes,
    filename: str,
    expected_job_id: str,
    out_q: Any,
) -> None:
    os.environ["SONORA_STATE_BACKEND"] = "postgres"
    os.environ["SONORA_POSTGRES_DSN"] = dsn
    os.environ["SONORA_CREDENTIAL_PEPPER"] = pepper
    os.environ["SONORA_STATE_DB"] = sqlite_path

    import server as srv
    from fastapi.testclient import TestClient

    storage, job_store, leases, repo, cm = _build_pg_stack(storage_dir, dsn, pepper)
    chunk_calls = 0
    polish_calls = 0

    def _chunk_exec(**_kwargs: Any):
        nonlocal chunk_calls
        chunk_calls += 1
        return ([_make_seg(1.0, 4.0, "no deberia llamarse")], ["no"])

    def _polish_exec(**kwargs: Any):
        nonlocal polish_calls
        polish_calls += 1
        return kwargs["script"]

    try:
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
            patch.object(srv, "_LOCAL_POLISH_EXECUTOR_OVERRIDE", _polish_exec),
            patch.object(srv, "_LOCAL_DURATION_OVERRIDE", SIX_BLOCK_DURATION_SEC),
            patch.object(srv, "_JOBS", {}),
            patch.object(srv, "_ENQUEUED_DURABLE_JOBS", set()),
            patch.object(srv, "_STARTUP_COMPLETED", False),
        ):
            with TestClient(srv.app) as client:
                headers = {"X-Client-Id": client_id, "Authorization": f"Bearer {client_secret}"}
                r_status = client.get(f"/jobs/{expected_job_id}", headers=headers)
                r_upload = client.post(
                    "/jobs/upload",
                    headers={**headers, "Content-Type": "application/octet-stream"},
                    params={"mode": "both", "filename": filename},
                    content=proxy_bytes,
                )
                out_q.put(
                    {
                        "pid": os.getpid(),
                        "status_http": r_status.status_code,
                        "upload_http": r_upload.status_code,
                        "upload_job_id": r_upload.json().get("job_id") if r_upload.status_code == 200 else None,
                        "chunk_calls": chunk_calls,
                        "polish_calls": polish_calls,
                    }
                )
    finally:
        repo.close()
        leases.close()


def _mp_worker_f_concurrent_upload(
    storage_dir: str,
    cache_dir: str,
    work_dir: str,
    dsn: str,
    pepper: str,
    client_id: str,
    client_secret: str,
    proxy_bytes: bytes,
    filename: str,
    barrier_file: str,
    out_q: Any,
) -> None:
    os.environ["SONORA_STATE_BACKEND"] = "postgres"
    os.environ["SONORA_POSTGRES_DSN"] = dsn
    os.environ["SONORA_CREDENTIAL_PEPPER"] = pepper

    import server as srv
    from fastapi.testclient import TestClient

    storage, job_store, leases, repo, cm = _build_pg_stack(storage_dir, dsn, pepper)
    executed_blocks: list[int] = []

    def _chunk_exec(**kwargs: Any):
        idx = int(kwargs["chunk_tag"]) - 1
        offset = float(kwargs["offset"])
        executed_blocks.append(idx)
        return ([_make_seg(offset + 2.0, offset + 5.0, f"Concurrente {idx}")], [f"Sum {idx}"])

    try:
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
            patch.object(srv, "_LOCAL_DURATION_OVERRIDE", BLOCK_DURATION_SEC),
            patch.object(srv, "_JOBS", {}),
            patch.object(srv, "_ENQUEUED_DURABLE_JOBS", set()),
            patch.object(srv, "_STARTUP_COMPLETED", False),
        ):
            with TestClient(srv.app) as client:
                # Sincronizar ambos procesos antes de lanzar POST /jobs/upload simultáneamente
                bf = Path(barrier_file)
                my_flag = bf.with_name(f"{bf.name}.{os.getpid()}")
                my_flag.write_text("ready", encoding="utf-8")
                t0 = time.time()
                while len(list(bf.parent.glob(f"{bf.name}.*"))) < 2 and time.time() - t0 < 10.0:
                    time.sleep(0.01)

                headers = {
                    "X-Client-Id": client_id,
                    "Authorization": f"Bearer {client_secret}",
                    "Content-Type": "application/octet-stream",
                }
                resp = client.post(
                    "/jobs/upload",
                    headers=headers,
                    params={"mode": "both", "filename": filename},
                    content=proxy_bytes,
                )
                jid = resp.json().get("job_id") if resp.status_code == 200 else None
                out_q.put(
                    {
                        "pid": os.getpid(),
                        "http_status": resp.status_code,
                        "job_id": jid,
                        "executed_count": len(executed_blocks),
                    }
                )
    finally:
        repo.close()
        leases.close()


def _mp_worker_h_verify_quota_across_restart(
    dsn: str,
    pepper: str,
    scope: str,
    limit: int,
    out_q: Any,
) -> None:
    cfg = PostgresConfig(dsn=dsn, credential_pepper=pepper)
    repo = PostgresStateRepository(cfg)
    try:
        set_quota_state_repository(repo)
        usage = get_daily_gemini_usage(scope=scope, max_tokens_override=limit, state_repository=repo)
        blocked = False
        try:
            check_gemini_quota_before_call(
                estimated_tokens=50_000,
                scope=scope,
                max_tokens_override=limit,
                state_repository=repo,
            )
        except GeminiQuotaLimitError:
            blocked = True
        out_q.put({"pid": os.getpid(), "usage": usage, "blocked": blocked})
    finally:
        set_quota_state_repository(None)
        repo.close()


@unittest.skipUnless(
    _real_pg_enabled(),
    "Requiere SONORA_POSTGRES_RUN_REAL_TESTS=1 y SONORA_POSTGRES_TEST_DSN con PostgreSQL real.",
)
class TestPhase36C3PersistenceRecovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import psycopg

        cls.dsn = _test_dsn()
        cls.pepper = _test_pepper()
        cls.mp_ctx = multiprocessing.get_context("spawn")
        cls._tmp = tempfile.TemporaryDirectory(prefix="sonorad_36c3_", ignore_cleanup_errors=True)
        cls.root = Path(cls._tmp.name)

        with psycopg.connect(cls.dsn, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DROP TABLE IF EXISTS job_leases, job_fencing_counters, quota_reservations, quota_records, "
                    "package_owners, client_credentials, checkpoint_references, jobs, schema_migrations CASCADE"
                )
        cls.init_storage, _, cls.init_leases, cls.init_repo, _ = _build_pg_stack(
            str(cls.root / "init_storage"), cls.dsn, cls.pepper
        )
        cls.init_repo.apply_migrations()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.init_repo.close()
        cls.init_leases.close()
        cls._tmp.cleanup()

    def _new_case_dirs(self, name: str) -> tuple[Path, Path, Path]:
        base = self.root / name
        storage_dir = base / "storage"
        cache_dir = base / "cache"
        work_dir = base / "work"
        for d in (storage_dir, cache_dir, work_dir):
            d.mkdir(parents=True, exist_ok=True)
        return storage_dir, cache_dir, work_dir

    def _seed_job(
        self,
        storage: LocalSimulatedObjectStorage,
        repo: PostgresStateRepository,
        job_id: str,
        work_id: str,
        *,
        owner_id: str = "cli_36c3",
        mode: str = "both",
    ) -> tuple[str, str, bytes]:
        proxy_bytes = _make_proxy_bytes(job_id)
        psha = hashlib.sha256(proxy_bytes).hexdigest()
        pkey = DurableJobStore.proxy_object_key(job_id, psha)
        storage.put_bytes(pkey, proxy_bytes, content_type="video/mp4")
        repo.create_job(
            job_id=job_id,
            work_id=work_id,
            owner_id=owner_id,
            source_kind="local",
            mode=mode,
            original_filename=f"{job_id}.mp4",
            proxy_sha256=psha,
            processing_params={"mode": mode, "extended_ad": False, "general": True, "analysis_fps": 1.0},
        )
        repo.update_job_state(job_id, DurableJobState.UPLOADED, proxy_sha256=psha, proxy_key=pkey)
        return pkey, psha, proxy_bytes

    def test_scenario_a_crash_after_block_3_of_6(self) -> None:
        import server as srv

        storage_dir, cache_dir, work_dir = self._new_case_dirs("case_a")
        storage, job_store, leases, repo, cm = _build_pg_stack(str(storage_dir), self.dsn, self.pepper)
        try:
            pkey, _, _ = self._seed_job(storage, repo, "job_36c3_a", "vid_36c3_a")
            run1_exec: list[int] = []
            run1_polish = 0
            tokens_run1 = 0

            def _exec_fail_at_4(**kwargs: Any):
                nonlocal tokens_run1
                idx = int(kwargs["chunk_tag"]) - 1
                offset = float(kwargs["offset"])
                if idx == 3:
                    raise RuntimeError("Simulated crash at block 4/6")
                run1_exec.append(idx)
                tokens_run1 += VISUAL_TOKENS_PER_BLOCK
                return ([_make_seg(offset + 2.0, offset + 6.0, f"AD bloque {idx + 1}")], [f"Res {idx + 1}"])

            def _polish_1(**kwargs: Any):
                nonlocal run1_polish
                run1_polish += 1
                return kwargs["script"]

            events1: list[dict[str, Any]] = []
            with patch.object(srv, "JOBS_WORK_ROOT", work_dir):
                with self.assertRaises(RuntimeError):
                    srv.execute_durable_local_pipeline(
                        "job_36c3_a",
                        storage=storage,
                        job_store=job_store,
                        checkpoint_manager=cm,
                        chunk_executor=_exec_fail_at_4,
                        polish_executor=_polish_1,
                        duration_override=SIX_BLOCK_DURATION_SEC,
                        target_overlay_root=cache_dir,
                        worker_id="worker-a1",
                        events_sink=events1,
                    )

            self.assertEqual(run1_exec, [0, 1, 2])
            self.assertEqual(run1_polish, 0)
            self.assertTrue(storage.exists(pkey), "Proxy must be preserved when job is RECOVERABLE")

            run2_exec: list[int] = []
            run2_polish = 0
            tokens_run2 = 0

            def _exec_complete(**kwargs: Any):
                nonlocal tokens_run2
                idx = int(kwargs["chunk_tag"]) - 1
                offset = float(kwargs["offset"])
                run2_exec.append(idx)
                tokens_run2 += VISUAL_TOKENS_PER_BLOCK
                return ([_make_seg(offset + 2.0, offset + 6.0, f"AD bloque {idx + 1}")], [f"Res {idx + 1}"])

            def _polish_2(**kwargs: Any):
                nonlocal run2_polish, tokens_run2
                run2_polish += 1
                tokens_run2 += POLISH_TOKENS
                sc: EpisodeScript = kwargs["script"]
                return EpisodeScript(
                    summary=sc.summary,
                    segments=[s.model_copy(update={"text": f"{s.text} pulido"}) for s in sc.segments],
                )

            events2: list[dict[str, Any]] = []
            with patch.object(srv, "JOBS_WORK_ROOT", work_dir):
                final = srv.execute_durable_local_pipeline(
                    "job_36c3_a",
                    storage=storage,
                    job_store=job_store,
                    checkpoint_manager=cm,
                    chunk_executor=_exec_complete,
                    polish_executor=_polish_2,
                    duration_override=SIX_BLOCK_DURATION_SEC,
                    target_overlay_root=cache_dir,
                    worker_id="worker-a2",
                    events_sink=events2,
                )

            self.assertEqual(final.state, DurableJobState.COMPLETED)
            self.assertEqual(run2_exec, [3, 4, 5])
            self.assertEqual(run2_polish, 1)
            self.assertEqual(tokens_run1 + tokens_run2, 6 * VISUAL_TOKENS_PER_BLOCK + POLISH_TOKENS)
            self.assertFalse(storage.exists(pkey), "Temp proxy must be deleted after COMPLETED")
            ev_names = {e["event"] for e in events2}
            self.assertIn("CONSOLIDATED_SCRIPT_SAVED", ev_names)
            self.assertIn("POLISHED_SCRIPT_SAVED", ev_names)
            self.assertIn("TEMP_PROXY_DELETED", ev_names)
        finally:
            repo.close()
            leases.close()

    def test_scenario_b_crash_after_block_6_pre_polish(self) -> None:
        import server as srv

        storage_dir, cache_dir, work_dir = self._new_case_dirs("case_b")
        storage, job_store, leases, repo, cm = _build_pg_stack(str(storage_dir), self.dsn, self.pepper)
        try:
            pkey, _, _ = self._seed_job(storage, repo, "job_36c3_b", "vid_36c3_b")
            run1_exec: list[int] = []

            def _exec_all(**kwargs: Any):
                idx = int(kwargs["chunk_tag"]) - 1
                offset = float(kwargs["offset"])
                run1_exec.append(idx)
                return ([_make_seg(offset + 3.0, offset + 7.0, f"AD B{idx + 1}")], [f"Res B{idx + 1}"])

            def _polish_fail(**_kwargs: Any):
                raise RuntimeError("Simulated crash before polish completes")

            with patch.object(srv, "JOBS_WORK_ROOT", work_dir):
                with self.assertRaises(RuntimeError):
                    srv.execute_durable_local_pipeline(
                        "job_36c3_b",
                        storage=storage,
                        job_store=job_store,
                        checkpoint_manager=cm,
                        chunk_executor=_exec_all,
                        polish_executor=_polish_fail,
                        duration_override=SIX_BLOCK_DURATION_SEC,
                        target_overlay_root=cache_dir,
                        worker_id="worker-b1",
                    )

            self.assertEqual(run1_exec, [0, 1, 2, 3, 4, 5])
            self.assertTrue(storage.exists(pkey))

            # Simular pérdida total del directorio temporal (incluyendo polished_cache efímero)
            shutil.rmtree(work_dir, ignore_errors=True)
            work_dir.mkdir(parents=True, exist_ok=True)

            run2_exec: list[int] = []
            run2_polish = 0

            def _exec_should_not_run(**kwargs: Any):
                run2_exec.append(int(kwargs["chunk_tag"]) - 1)
                return ([], [])

            def _polish_ok(**kwargs: Any):
                nonlocal run2_polish
                run2_polish += 1
                sc: EpisodeScript = kwargs["script"]
                return EpisodeScript(
                    summary=sc.summary,
                    segments=[s.model_copy(update={"text": f"{s.text} [es-MX]"}) for s in sc.segments],
                )

            with patch.object(srv, "JOBS_WORK_ROOT", work_dir):
                final = srv.execute_durable_local_pipeline(
                    "job_36c3_b",
                    storage=storage,
                    job_store=job_store,
                    checkpoint_manager=cm,
                    chunk_executor=_exec_should_not_run,
                    polish_executor=_polish_ok,
                    duration_override=SIX_BLOCK_DURATION_SEC,
                    target_overlay_root=cache_dir,
                    worker_id="worker-b2",
                )

            self.assertEqual(final.state, DurableJobState.COMPLETED)
            self.assertEqual(run2_exec, [])
            self.assertEqual(run2_polish, 1)
            self.assertFalse(storage.exists(pkey))
        finally:
            repo.close()
            leases.close()

    def test_scenario_c_crash_after_polish_zero_gemini_calls_even_without_proxy(self) -> None:
        import server as srv

        storage_dir, cache_dir, work_dir = self._new_case_dirs("case_c")
        storage, job_store, leases, repo, cm = _build_pg_stack(str(storage_dir), self.dsn, self.pepper)
        try:
            pkey, _, _ = self._seed_job(storage, repo, "job_36c3_c", "vid_36c3_c")
            run1_exec: list[int] = []
            run1_polish = 0

            def _exec_all(**kwargs: Any):
                idx = int(kwargs["chunk_tag"]) - 1
                offset = float(kwargs["offset"])
                run1_exec.append(idx)
                return ([_make_seg(offset + 2.0, offset + 6.0, f"AD C{idx + 1}")], [f"Res C{idx + 1}"])

            def _polish_ok(**kwargs: Any):
                nonlocal run1_polish
                run1_polish += 1
                sc: EpisodeScript = kwargs["script"]
                return EpisodeScript(
                    summary=sc.summary,
                    segments=[s.model_copy(update={"text": f"{s.text} (pulido)"}) for s in sc.segments],
                )

            def _crash_before_manifest(_jid: str, _wid: str, _lease: Any):
                raise RuntimeError("Simulated OOM at 87% after polish")

            with patch.object(srv, "JOBS_WORK_ROOT", work_dir):
                with self.assertRaises(RuntimeError):
                    srv.execute_durable_local_pipeline(
                        "job_36c3_c",
                        storage=storage,
                        job_store=job_store,
                        checkpoint_manager=cm,
                        chunk_executor=_exec_all,
                        polish_executor=_polish_ok,
                        duration_override=SIX_BLOCK_DURATION_SEC,
                        target_overlay_root=cache_dir,
                        worker_id="worker-c1",
                        before_manifest_commit_hook=_crash_before_manifest,
                    )

            self.assertEqual(len(run1_exec), 6)
            self.assertEqual(run1_polish, 1)

            # Borrar directorio temporal Y borrar el proxy privado (simular limpieza previa)
            shutil.rmtree(work_dir, ignore_errors=True)
            work_dir.mkdir(parents=True, exist_ok=True)
            storage.delete(pkey)
            self.assertFalse(storage.exists(pkey))

            run2_exec: list[int] = []
            run2_polish = 0
            events2: list[dict[str, Any]] = []

            def _exec_forbidden(**kwargs: Any):
                run2_exec.append(int(kwargs["chunk_tag"]) - 1)
                return ([], [])

            def _polish_forbidden(**kwargs: Any):
                nonlocal run2_polish
                run2_polish += 1
                return kwargs["script"]

            with patch.object(srv, "JOBS_WORK_ROOT", work_dir):
                final = srv.execute_durable_local_pipeline(
                    "job_36c3_c",
                    storage=storage,
                    job_store=job_store,
                    checkpoint_manager=cm,
                    chunk_executor=_exec_forbidden,
                    polish_executor=_polish_forbidden,
                    duration_override=None,
                    target_overlay_root=cache_dir,
                    worker_id="worker-c2",
                    events_sink=events2,
                )

            self.assertEqual(final.state, DurableJobState.COMPLETED)
            self.assertEqual(run2_exec, [])
            self.assertEqual(run2_polish, 0)
            self.assertIn("POLISHED_SCRIPT_REUSED", {e["event"] for e in events2})
            self.assertTrue(bool(final.manifest_key and storage.exists(final.manifest_key)))
        finally:
            repo.close()
            leases.close()

    def test_scenario_d_full_restart_and_ephemeral_wipe_multiprocess(self) -> None:
        import server as srv

        storage_dir, cache_dir, work_dir = self._new_case_dirs("case_d")
        sqlite_path = self.root / "case_d" / "ephemeral_state.sqlite3"
        storage, job_store, leases, repo, cm = _build_pg_stack(str(storage_dir), self.dsn, self.pepper)
        try:
            self._seed_job(storage, repo, "job_36c3_d", "vid_36c3_d")

            def _exec_half(**kwargs: Any):
                idx = int(kwargs["chunk_tag"]) - 1
                offset = float(kwargs["offset"])
                if idx == 3:
                    raise RuntimeError("Simulated container crash")
                return ([_make_seg(offset + 2.0, offset + 5.0, f"D bloque {idx + 1}")], [f"Res D{idx + 1}"])

            with patch.object(srv, "JOBS_WORK_ROOT", work_dir):
                with self.assertRaises(RuntimeError):
                    srv.execute_durable_local_pipeline(
                        "job_36c3_d",
                        storage=storage,
                        job_store=job_store,
                        checkpoint_manager=cm,
                        chunk_executor=_exec_half,
                        duration_override=SIX_BLOCK_DURATION_SEC,
                        target_overlay_root=cache_dir,
                        worker_id="worker-d1",
                    )

            # Borrar TODO lo efímero local (cache, work y SQLite)
            shutil.rmtree(cache_dir, ignore_errors=True)
            shutil.rmtree(work_dir, ignore_errors=True)
            cache_dir.mkdir(parents=True, exist_ok=True)
            work_dir.mkdir(parents=True, exist_ok=True)
            if sqlite_path.exists():
                sqlite_path.unlink()

            out_q = self.mp_ctx.Queue()
            proc = self.mp_ctx.Process(
                target=_mp_worker_d_recover_and_complete,
                args=(str(storage_dir), str(cache_dir), str(work_dir), str(sqlite_path), self.dsn, self.pepper, "job_36c3_d", out_q),
            )
            proc.start()
            proc.join(timeout=25.0)
            self.assertEqual(proc.exitcode, 0)
            res = out_q.get(timeout=5.0)
            self.assertNotEqual(res["pid"], os.getpid())
            self.assertEqual(res["state"], DurableJobState.COMPLETED.value)
            self.assertEqual(res["executed_blocks"], [3, 4, 5])
            self.assertEqual(res["polish_calls"], 1)
            self.assertTrue(res["manifest_exists"])
            self.assertFalse(res["proxy_exists"])
        finally:
            repo.close()
            leases.close()

    def test_scenario_e_android_retry_auth_and_dedup_after_restart(self) -> None:
        import server as srv
        from fastapi.testclient import TestClient

        storage_dir, cache_dir, work_dir = self._new_case_dirs("case_e")
        sqlite_path = self.root / "case_e" / "ephemeral_state.sqlite3"
        storage, job_store, leases, repo, cm = _build_pg_stack(str(storage_dir), self.dsn, self.pepper)
        proxy_bytes = _make_proxy_bytes("android_retry_e")
        try:
            with (
                patch.object(srv, "_DURABLE_STORAGE", storage),
                patch.object(srv, "_DURABLE_JOB_STORE", job_store),
                patch.object(srv, "_LEASE_COORDINATOR", leases),
                patch.object(srv, "_STATE_REPOSITORY", repo),
                patch.object(srv, "_STATE_BACKEND", "postgres"),
                patch.object(srv, "_CHECKPOINT_MANAGER", cm),
                patch.object(srv, "CACHE_ROOT", cache_dir),
                patch.object(srv, "JOBS_WORK_ROOT", work_dir),
                patch.object(srv, "_LOCAL_CHUNK_EXECUTOR_OVERRIDE", lambda **kw: ([_make_seg(float(kw["offset"]) + 1.0, float(kw["offset"]) + 4.0, "E ok")], ["E"])),
                patch.object(srv, "_LOCAL_DURATION_OVERRIDE", BLOCK_DURATION_SEC),
                patch.object(srv, "_JOBS", {}),
                patch.object(srv, "_ENQUEUED_DURABLE_JOBS", set()),
                patch.object(srv, "_STARTUP_COMPLETED", False),
                patch.dict(os.environ, {"SONORA_STATE_DB": str(sqlite_path)}),
            ):
                with TestClient(srv.app) as client:
                    reg = client.post("/auth/register").json()
                    headers = {
                        "X-Client-Id": reg["client_id"],
                        "Authorization": f"Bearer {reg['client_secret']}",
                        "Content-Type": "application/octet-stream",
                    }
                    up = client.post(
                        "/jobs/upload",
                        headers=headers,
                        params={"mode": "both", "filename": "ep_e.mp4"},
                        content=proxy_bytes,
                    )
                    self.assertEqual(up.status_code, 200)
                    job_id = up.json()["job_id"]
                    deadline = time.time() + 15.0
                    while time.time() < deadline:
                        cur = repo.get_job(job_id)
                        st_resp = client.get(f"/jobs/{job_id}", headers={"X-Client-Id": reg["client_id"], "Authorization": f"Bearer {reg['client_secret']}"})
                        st_json = st_resp.json() if st_resp.status_code == 200 else {}
                        if cur is not None and cur.state == DurableJobState.COMPLETED and st_json.get("status") == "completed":
                            break
                        time.sleep(0.05)

            # Usar un SQLite completamente nuevo y borrar cachés locales antes del segundo proceso
            sqlite_path_restart = self.root / "case_e" / "ephemeral_state_after_restart.sqlite3"
            if sqlite_path_restart.exists():
                sqlite_path_restart.unlink()
            try:
                if sqlite_path.exists():
                    sqlite_path.unlink()
            except PermissionError:
                pass
            shutil.rmtree(cache_dir, ignore_errors=True)
            cache_dir.mkdir(parents=True, exist_ok=True)

            out_q = self.mp_ctx.Queue()
            proc = self.mp_ctx.Process(
                target=_mp_worker_e_retry_auth_after_restart,
                args=(
                    str(storage_dir),
                    str(cache_dir),
                    str(work_dir),
                    str(sqlite_path_restart),
                    self.dsn,
                    self.pepper,
                    reg["client_id"],
                    reg["client_secret"],
                    proxy_bytes,
                    "ep_e.mp4",
                    job_id,
                    out_q,
                ),
            )
            proc.start()
            proc.join(timeout=25.0)
            self.assertEqual(proc.exitcode, 0)
            res = out_q.get(timeout=5.0)
            self.assertEqual(res["status_http"], 200)
            self.assertEqual(res["upload_http"], 200)
            self.assertEqual(res["upload_job_id"], job_id)
            self.assertEqual(res["chunk_calls"], 0)
            self.assertEqual(res["polish_calls"], 0)
        finally:
            repo.close()
            leases.close()

    def test_scenario_f_simultaneous_upload_deduplicates_with_advisory_lock(self) -> None:
        import psycopg
        import server as srv
        from fastapi.testclient import TestClient

        storage_dir, cache_dir, work_dir = self._new_case_dirs("case_f")
        storage, job_store, leases, repo, cm = _build_pg_stack(str(storage_dir), self.dsn, self.pepper)
        proxy_bytes = _make_proxy_bytes("simultaneous_f_video")
        psha = hashlib.sha256(proxy_bytes).hexdigest()
        barrier = self.root / "case_f" / "barrier"
        try:
            with (
                patch.object(srv, "_DURABLE_STORAGE", storage),
                patch.object(srv, "_DURABLE_JOB_STORE", job_store),
                patch.object(srv, "_LEASE_COORDINATOR", leases),
                patch.object(srv, "_STATE_REPOSITORY", repo),
                patch.object(srv, "_STATE_BACKEND", "postgres"),
                patch.object(srv, "_CHECKPOINT_MANAGER", cm),
                patch.object(srv, "CACHE_ROOT", cache_dir),
                patch.object(srv, "JOBS_WORK_ROOT", work_dir),
                patch.object(srv, "_JOBS", {}),
                patch.object(srv, "_ENQUEUED_DURABLE_JOBS", set()),
                patch.object(srv, "_STARTUP_COMPLETED", False),
            ):
                with TestClient(srv.app) as client:
                    reg = client.post("/auth/register").json()

            out_q = self.mp_ctx.Queue()
            p1 = self.mp_ctx.Process(
                target=_mp_worker_f_concurrent_upload,
                args=(
                    str(storage_dir), str(cache_dir), str(work_dir), self.dsn, self.pepper,
                    reg["client_id"], reg["client_secret"], proxy_bytes, "ep_f.mp4", str(barrier), out_q,
                ),
            )
            p2 = self.mp_ctx.Process(
                target=_mp_worker_f_concurrent_upload,
                args=(
                    str(storage_dir), str(cache_dir), str(work_dir), self.dsn, self.pepper,
                    reg["client_id"], reg["client_secret"], proxy_bytes, "ep_f.mp4", str(barrier), out_q,
                ),
            )
            p1.start()
            p2.start()
            p1.join(timeout=25.0)
            p2.join(timeout=25.0)
            self.assertEqual(p1.exitcode, 0)
            self.assertEqual(p2.exitcode, 0)
            r1 = out_q.get(timeout=5.0)
            r2 = out_q.get(timeout=5.0)
            self.assertEqual(r1["http_status"], 200)
            self.assertEqual(r2["http_status"], 200)
            self.assertEqual(r1["job_id"], r2["job_id"])

            with psycopg.connect(self.dsn) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT COUNT(*) FROM jobs WHERE owner_id = %s AND proxy_sha256 = %s AND mode = 'both'",
                        (reg["client_id"], psha),
                    )
                    self.assertEqual(int(cur.fetchone()[0]), 1)
        finally:
            repo.close()
            leases.close()

    def test_scenario_g_corrupt_and_tampered_blocks_only_reprocess_damaged(self) -> None:
        import server as srv

        storage_dir, cache_dir, work_dir = self._new_case_dirs("case_g")
        storage, job_store, leases, repo, cm = _build_pg_stack(str(storage_dir), self.dsn, self.pepper)
        try:
            self._seed_job(storage, repo, "job_36c3_g", "vid_36c3_g")

            def _exec_all(**kwargs: Any):
                idx = int(kwargs["chunk_tag"]) - 1
                offset = float(kwargs["offset"])
                return ([_make_seg(offset + 2.0, offset + 5.0, f"AD G{idx + 1}")], [f"Res G{idx + 1}"])

            def _polish_fail(**_kwargs: Any):
                raise RuntimeError("Stop after saving all 6 blocks")

            with patch.object(srv, "JOBS_WORK_ROOT", work_dir):
                with self.assertRaises(RuntimeError):
                    srv.execute_durable_local_pipeline(
                        "job_36c3_g",
                        storage=storage,
                        job_store=job_store,
                        checkpoint_manager=cm,
                        chunk_executor=_exec_all,
                        polish_executor=_polish_fail,
                        duration_override=SIX_BLOCK_DURATION_SEC,
                        target_overlay_root=cache_dir,
                        worker_id="worker-g1",
                    )

            # Corromper bloque 2 (idx=1: alterar contenido conservando JSON válido -> mismatch SHA-256)
            # y bloque 5 (idx=4: JSON corrupto ilegible)
            refs = {r.block_index: r for r in repo.list_checkpoint_references("job_36c3_g")}
            b1_raw = storage.get_json(refs[1].object_key)
            assert b1_raw is not None
            b1_raw["model_used"] = "tampered-model"
            storage.put_json(refs[1].object_key, b1_raw)
            storage.put_bytes(refs[4].object_key, b"{corrupt-json-truncated", content_type="application/json")

            run2_exec: list[int] = []
            run2_polish = 0

            def _exec_retry(**kwargs: Any):
                idx = int(kwargs["chunk_tag"]) - 1
                offset = float(kwargs["offset"])
                run2_exec.append(idx)
                return ([_make_seg(offset + 2.0, offset + 5.0, f"AD G{idx + 1} repaired")], [f"Res G{idx + 1}"])

            def _polish_ok(**kwargs: Any):
                nonlocal run2_polish
                run2_polish += 1
                return kwargs["script"]

            with patch.object(srv, "JOBS_WORK_ROOT", work_dir):
                final = srv.execute_durable_local_pipeline(
                    "job_36c3_g",
                    storage=storage,
                    job_store=job_store,
                    checkpoint_manager=cm,
                    chunk_executor=_exec_retry,
                    polish_executor=_polish_ok,
                    duration_override=SIX_BLOCK_DURATION_SEC,
                    target_overlay_root=cache_dir,
                    worker_id="worker-g2",
                )

            self.assertEqual(final.state, DurableJobState.COMPLETED)
            self.assertEqual(run2_exec, [1, 4])
            self.assertEqual(run2_polish, 1)
        finally:
            repo.close()
            leases.close()

    def test_scenario_h_daily_quota_persists_in_postgres_across_restart(self) -> None:
        cfg = PostgresConfig(dsn=self.dsn, credential_pepper=self.pepper)
        repo = PostgresStateRepository(cfg)
        scope = "test_36c3_quota"
        try:
            set_quota_state_repository(repo)
            record_gemini_usage(
                prompt_tokens=160_000,
                output_tokens=28_000,
                total_tokens=188_000,
                model="gemini-2.5-flash",
                scope=scope,
                state_repository=repo,
            )
            out_q = self.mp_ctx.Queue()
            proc = self.mp_ctx.Process(
                target=_mp_worker_h_verify_quota_across_restart,
                args=(self.dsn, self.pepper, scope, 200_000, out_q),
            )
            proc.start()
            proc.join(timeout=15.0)
            self.assertEqual(proc.exitcode, 0)
            res = out_q.get(timeout=5.0)
            self.assertNotEqual(res["pid"], os.getpid())
            self.assertEqual(res["usage"]["prompt_tokens"], 160_000)
            self.assertEqual(res["usage"]["output_tokens"], 28_000)
            self.assertEqual(res["usage"]["total_tokens"], 188_000)
            self.assertEqual(res["usage"]["requests"], 1)
            self.assertTrue(res["blocked"])
        finally:
            set_quota_state_repository(None)
            repo.close()


if __name__ == "__main__":
    unittest.main()
