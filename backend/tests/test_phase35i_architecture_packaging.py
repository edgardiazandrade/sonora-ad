"""Pruebas de Fase 3.5I — Empaquetado, migraciones concurrentes, ownership cached-local_*,
cuotas Gemini unificadas y gestión acotada de conexiones PostgreSQL.

Incluye:
- Pruebas unitarias / de empaquetado / de gestor de conexiones (siempre ejecutables).
- Pruebas de integración real contra PostgreSQL 16.16 con procesos independientes (`spawn`)
  cuando `SONORA_POSTGRES_RUN_REAL_TESTS=1` y `SONORA_POSTGRES_TEST_DSN` están definidos.
"""

from __future__ import annotations

import importlib.util
import multiprocessing
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from src.durable_storage import DurableJobStore, LocalSimulatedObjectStorage
from src.gemini_quota import (
    GeminiQuotaLimitError,
    check_gemini_quota_before_call,
    expire_stale_gemini_reservations,
    gemini_quota_reservation,
    get_daily_gemini_usage,
    record_gemini_usage,
    release_gemini_quota,
    reserve_gemini_quota,
    set_quota_state_repository,
)
from src.lease_coordinator import LocalLeaseCoordinator
from src.postgres_state_repository import (
    DEFAULT_MIGRATIONS_DIR,
    MIGRATION_ADVISORY_LOCK_KEY,
    PostgresConfig,
    PostgresConnectionManager,
    PostgresStateRepository,
)
from src.state_repository import LocalStateRepository, StateRepositoryUnavailableError


def _real_pg_enabled() -> bool:
    if (os.getenv("SONORA_POSTGRES_RUN_REAL_TESTS") or "").strip() != "1":
        return False
    dsn = (os.getenv("SONORA_POSTGRES_TEST_DSN") or "").strip()
    has_driver = bool(importlib.util.find_spec("psycopg") or importlib.util.find_spec("psycopg2"))
    return bool(dsn and has_driver)


def _pg_worker_apply_migrations(dsn: str, pepper: str, barrier_file: str, q: Any) -> None:
    """Worker OS independiente que intenta aplicar migraciones simultáneamente."""
    try:
        repo = PostgresStateRepository(PostgresConfig(dsn=dsn, credential_pepper=pepper))
        # Esperar señal de arranque simultáneo
        deadline = time.monotonic() + 10.0
        while not Path(barrier_file).exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        applied = repo.apply_migrations()
        repo.close()
        q.put({"ok": True, "pid": os.getpid(), "applied": applied})
    except Exception as exc:
        q.put({"ok": False, "pid": os.getpid(), "err": f"{type(exc).__name__}: {exc}"})


def _pg_worker_compete_quota(
    dsn: str,
    pepper: str,
    scope: str,
    est_tokens: int,
    max_tokens: int,
    barrier_file: str,
    q: Any,
) -> None:
    """Worker OS independiente que compite por el último bloque de cuota diaria en PostgreSQL."""
    try:
        repo = PostgresStateRepository(PostgresConfig(dsn=dsn, credential_pepper=pepper))
        deadline = time.monotonic() + 10.0
        while not Path(barrier_file).exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        try:
            res = reserve_gemini_quota(
                est_tokens,
                scope=scope,
                max_tokens_override=max_tokens,
                state_repository=repo,
            )
            q.put({"ok": True, "reserved": True, "rid": res.reservation_id, "pid": os.getpid()})
        except GeminiQuotaLimitError:
            q.put({"ok": True, "reserved": False, "rid": None, "pid": os.getpid()})
        finally:
            repo.close()
    except Exception as exc:
        q.put({"ok": False, "err": f"{type(exc).__name__}: {exc}", "pid": os.getpid()})


def _pg_worker_check_cached_ownership(
    dsn: str,
    pepper: str,
    store_dir: str,
    work_id: str,
    owner_cid: str,
    owner_sec: str,
    other_cid: str,
    other_sec: str,
    q: Any,
) -> None:
    """Instancia FastAPI independiente con SQLite local vacío verificando GET /jobs/cached-local_*."""
    try:
        tmp_state_dir = tempfile.mkdtemp(prefix="sonorad_35i_instB_")
        os.environ["SONORA_STATE_BACKEND"] = "postgres"
        os.environ["SONORA_POSTGRES_DSN"] = dsn
        os.environ["SONORA_CREDENTIAL_PEPPER"] = pepper
        os.environ["SONORA_OBJECT_STORAGE_BACKEND"] = "local"
        os.environ["SONORA_DURABLE_STORE_DIR"] = store_dir
        os.environ["SONORA_STATE_DB_PATH"] = str(Path(tmp_state_dir) / "empty_local.db")

        if str(BACKEND_ROOT) not in sys.path:
            sys.path.insert(0, str(BACKEND_ROOT))
        import server
        from fastapi.testclient import TestClient

        with TestClient(server.app) as client:
            r_owner = client.get(
                f"/jobs/cached-{work_id}",
                headers={"X-Client-Id": owner_cid, "Authorization": f"Bearer {owner_sec}"},
            )
            r_other = client.get(
                f"/jobs/cached-{work_id}",
                headers={"X-Client-Id": other_cid, "Authorization": f"Bearer {other_sec}"},
            )
            r_missing = client.get(
                "/jobs/cached-local_nonexistent_pkg",
                headers={"X-Client-Id": owner_cid, "Authorization": f"Bearer {owner_sec}"},
            )
            q.put(
                {
                    "ok": True,
                    "pid": os.getpid(),
                    "owner_status": r_owner.status_code,
                    "owner_video_id": (r_owner.json() or {}).get("video_id") if r_owner.status_code == 200 else None,
                    "other_status": r_other.status_code,
                    "missing_status": r_missing.status_code,
                }
            )
    except Exception as exc:
        q.put({"ok": False, "pid": os.getpid(), "err": f"{type(exc).__name__}: {exc}"})


class TestPhase35IPackagingAndDocs(unittest.TestCase):
    def test_01_requirements_declares_psycopg_and_boto3_without_duplicates(self) -> None:
        req_text = (BACKEND_ROOT / "requirements.txt").read_text(encoding="utf-8")
        lines = [ln.strip() for ln in req_text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        psycopg_lines = [ln for ln in lines if ln.lower().startswith("psycopg")]
        boto3_lines = [ln for ln in lines if ln.lower().startswith("boto3")]
        self.assertEqual(len(psycopg_lines), 1, f"Se esperaba exactamente una declaración de psycopg: {psycopg_lines}")
        self.assertIn("psycopg[binary]", psycopg_lines[0])
        self.assertEqual(len(boto3_lines), 1)

    def test_02_dockerfile_copies_migrations_and_preserves_security_and_tools(self) -> None:
        df_text = (BACKEND_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("COPY requirements.txt .", df_text)
        self.assertIn("COPY main.py server.py supervisor.py ./", df_text)
        self.assertIn("COPY src/ ./src/", df_text)
        self.assertIn("COPY migrations/ ./migrations/", df_text)
        self.assertIn("USER user", df_text)
        self.assertIn("ffmpeg", df_text)
        self.assertIn("quickjs", df_text)
        self.assertIn('CMD ["python", "supervisor.py"]', df_text)
        self.assertTrue((DEFAULT_MIGRATIONS_DIR / "001_initial_state_schema.sql").is_file())
        self.assertTrue((DEFAULT_MIGRATIONS_DIR / "002_leases_and_fencing.sql").is_file())

    def test_03_durable_configuration_doc_covers_all_required_vars_without_secrets(self) -> None:
        doc_path = BACKEND_ROOT / "docs" / "durable_configuration.md"
        self.assertTrue(doc_path.is_file())
        text = doc_path.read_text(encoding="utf-8")
        for var in (
            "SONORA_STATE_BACKEND",
            "SONORA_POSTGRES_DSN",
            "SONORA_CREDENTIAL_PEPPER",
            "SONORA_OBJECT_STORAGE_BACKEND",
            "SONORA_R2_ACCOUNT_ID",
            "SONORA_R2_ACCESS_KEY_ID",
            "SONORA_R2_SECRET_ACCESS_KEY",
            "SONORA_R2_BUCKET",
            "SONORA_R2_ENDPOINT_URL",
            "SONORA_R2_REGION",
            "GEMINI_DAILY_MAX_TOKENS",
            "SONORA_MAX_UPLOAD_MB",
        ):
            self.assertIn(var, text)
        self.assertIsNone(re.search(r"AKIA[0-9A-Z]{16}", text))


class _FakeConn:
    def __init__(self, cid: int) -> None:
        self.cid = cid
        self.closed = False

    def close(self) -> None:
        self.closed = True


class TestPhase35IConnectionManager(unittest.TestCase):
    def test_01_bounded_reuse_saturation_timeout_recovery_and_clean_close(self) -> None:
        seq = {"n": 0}
        max_concurrent = {"val": 0}
        current = {"val": 0}
        lock = threading.Lock()

        def _open() -> _FakeConn:
            with lock:
                seq["n"] += 1
                return _FakeConn(seq["n"])

        cm = PostgresConnectionManager(_open, max_size=2, acquire_timeout_sec=0.15, max_idle_sec=30.0)

        # 1. Concurrencia acotada a max_size=2 y reutilización
        def _worker() -> None:
            with cm.connection() as conn:
                with lock:
                    current["val"] += 1
                    max_concurrent["val"] = max(max_concurrent["val"], current["val"])
                time.sleep(0.03)
                with lock:
                    current["val"] -= 1
                self.assertFalse(conn.closed)

        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertLessEqual(max_concurrent["val"], 2)
        st = cm.stats()
        self.assertLessEqual(st["created"], 2)
        self.assertGreaterEqual(st["reused"], 2)

        # 2. Saturación controlada -> timeout explícito
        with cm.connection():
            with cm.connection():
                with self.assertRaises(StateRepositoryUnavailableError):
                    with cm.connection():
                        pass
        self.assertEqual(cm.stats()["timeouts"], 1)

        # 3. Descarte y recuperación ante error de transporte
        with self.assertRaises(RuntimeError):
            with cm.connection() as c_bad:
                bad_ref = c_bad
                raise RuntimeError("socket reset")
        self.assertTrue(bad_ref.closed)
        self.assertGreaterEqual(cm.stats()["discarded"], 1)
        with cm.connection() as c_fresh:
            self.assertFalse(c_fresh.closed)

        # 4. Cierre limpio y rechazo posterior + reopen
        cm.close()
        self.assertTrue(cm.stats()["closed"])
        self.assertEqual(cm.stats()["idle"], 0)
        with self.assertRaises(StateRepositoryUnavailableError):
            with cm.connection():
                pass
        cm.reopen()
        with cm.connection() as c_reopened:
            self.assertFalse(c_reopened.closed)
        cm.close()


class TestPhase35IGeminiQuotaUnification(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        storage = LocalSimulatedObjectStorage(root / "storage")
        js = DurableJobStore(storage)
        self.repo = LocalStateRepository(js, LocalLeaseCoordinator(), db_path_provider=root / "state.db")

    def tearDown(self) -> None:
        set_quota_state_repository(None)
        self._tmp.cleanup()

    def test_01_reserve_commit_release_idempotency_limit_error_and_expiry(self) -> None:
        scope = "test_35i_local"
        # 1. Reserva idempotente duplicada
        r1 = reserve_gemini_quota(12_000, scope=scope, max_tokens_override=30_000, idempotency_key="k-dup", state_repository=self.repo)
        r2 = reserve_gemini_quota(12_000, scope=scope, max_tokens_override=30_000, idempotency_key="k-dup", state_repository=self.repo)
        self.assertEqual(r1.reservation_id, r2.reservation_id)
        u = get_daily_gemini_usage(scope=scope, max_tokens_override=30_000, state_repository=self.repo)
        self.assertEqual(u["reserved_tokens"], 12_000)

        # 2. Límite diario excedido
        with self.assertRaises(GeminiQuotaLimitError):
            reserve_gemini_quota(25_000, scope=scope, max_tokens_override=30_000, state_repository=self.repo)

        # 3. Confirmación (commit)
        after = record_gemini_usage(
            prompt_tokens=8_000,
            output_tokens=2_000,
            total_tokens=10_000,
            scope=scope,
            reservation_id=r1.reservation_id,
            state_repository=self.repo,
        )
        self.assertEqual(after["requests"], 1)
        self.assertEqual(after["total_tokens"], 10_000)
        self.assertEqual(after["reserved_tokens"], 0)

        # 4. Context manager libera automáticamente tras error de Gemini
        with self.assertRaises(RuntimeError):
            with gemini_quota_reservation(15_000, scope=scope, max_tokens_override=30_000, state_repository=self.repo):
                u_mid = get_daily_gemini_usage(scope=scope, max_tokens_override=30_000, state_repository=self.repo)
                self.assertEqual(u_mid["reserved_tokens"], 15_000)
                raise RuntimeError("Gemini 503 simulated")
        u_after_err = get_daily_gemini_usage(scope=scope, max_tokens_override=30_000, state_repository=self.repo)
        self.assertEqual(u_after_err["reserved_tokens"], 0)

        # 5. Recuperación de reserva pendiente expirada tras reinicio
        r_stale = reserve_gemini_quota(10_000, scope=scope, max_tokens_override=30_000, state_repository=self.repo)
        self.assertIsNotNone(r_stale)
        expired_count = expire_stale_gemini_reservations(
            max_age_sec=0.0,
            now_ts=time.time() + 5.0,
            state_repository=self.repo,
        )
        self.assertEqual(expired_count, 1)
        u_recovered = get_daily_gemini_usage(scope=scope, max_tokens_override=30_000, state_repository=self.repo)
        self.assertEqual(u_recovered["reserved_tokens"], 0)

        # 6. Verificación de límite tras consumo
        check_gemini_quota_before_call(estimated_tokens=5_000, scope=scope, max_tokens_override=30_000, state_repository=self.repo)


@unittest.skipUnless(
    _real_pg_enabled(),
    "Pruebas reales PostgreSQL 3.5I omitidas: requiere SONORA_POSTGRES_RUN_REAL_TESTS=1 y SONORA_POSTGRES_TEST_DSN.",
)
class TestPhase35IPostgresReal(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dsn = (os.getenv("SONORA_POSTGRES_TEST_DSN") or "").strip()
        cls.pepper = "sonorad-phase35i-real-pg-pepper-key"
        cls.repo = PostgresStateRepository(PostgresConfig(dsn=cls.dsn, credential_pepper=cls.pepper))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.repo.close()

    def _drop_all_tables(self) -> None:
        def _op(cur: Any) -> None:
            cur.execute(
                """
                DROP TABLE IF EXISTS
                    job_leases,
                    job_fencing_counters,
                    checkpoint_references,
                    quota_reservations,
                    quota_records,
                    package_owners,
                    client_credentials,
                    jobs,
                    schema_migrations
                CASCADE
                """
            )

        self.repo._run_tx(_op)

    def test_01_concurrent_migrations_advisory_lock_rollback_and_idempotency(self) -> None:
        # A & B: Dos procesos independientes arrancan simultáneamente sobre BD limpia
        self._drop_all_tables()
        with tempfile.TemporaryDirectory() as tmp:
            barrier = Path(tmp) / "go.flag"
            ctx = multiprocessing.get_context("spawn")
            q = ctx.Queue()
            p1 = ctx.Process(target=_pg_worker_apply_migrations, args=(self.dsn, self.pepper, str(barrier), q))
            p2 = ctx.Process(target=_pg_worker_apply_migrations, args=(self.dsn, self.pepper, str(barrier), q))
            p1.start()
            p2.start()
            time.sleep(0.3)
            barrier.write_text("go", encoding="utf-8")
            p1.join(timeout=30)
            p2.join(timeout=30)
            res = [q.get(timeout=5), q.get(timeout=5)]
            self.assertTrue(all(r["ok"] for r in res), f"Error en migración concurrente: {res}")
            applied_lists = sorted([r["applied"] for r in res])
            self.assertEqual(applied_lists, [[], [1, 2]])
            self.assertGreater(MIGRATION_ADVISORY_LOCK_KEY, 0)

        # C: Fallo controlado en migración de prueba -> rollback limpio sin registrar versión
        with tempfile.TemporaryDirectory() as tmp_mdir:
            bad_sql = Path(tmp_mdir) / "999_broken_test_migration.sql"
            bad_sql.write_text(
                "CREATE TABLE tmp_should_rollback (id INT);\nSELECT * FROM non_existent_table_35i_xyz;",
                encoding="utf-8",
            )
            with self.assertRaises(StateRepositoryUnavailableError):
                self.repo.apply_migrations(Path(tmp_mdir))

            def _verify_rollback(cur: Any) -> tuple[bool, bool]:
                cur.execute("SELECT 1 FROM schema_migrations WHERE version = 999")
                has_ver = cur.fetchone() is not None
                cur.execute("SELECT to_regclass('public.tmp_should_rollback')")
                has_tbl = cur.fetchone()[0] is not None
                return has_ver, has_tbl

            has_ver, has_tbl = self.repo._run_tx(_verify_rollback)
            self.assertFalse(has_ver)
            self.assertFalse(has_tbl)

        # D & E: Reinicio e idempotencia
        self.assertEqual(self.repo.apply_migrations(), [])
        self.assertEqual(self.repo.apply_migrations(), [])

    def test_02_cached_local_ownership_across_two_instances_real_postgres(self) -> None:
        self.repo.apply_migrations()
        work_id = f"local_test35i_{int(time.time() * 1000)}"
        owner_cid = f"inst_owner_{int(time.time() * 1000)}"
        owner_sec = "owner-secret-35i-abcdef"
        other_cid = f"inst_other_{int(time.time() * 1000)}"
        other_sec = "other-secret-35i-abcdef"

        self.repo.register_client(client_id=owner_cid, client_secret=owner_sec, ip_hash="h1")
        self.repo.register_client(client_id=other_cid, client_secret=other_sec, ip_hash="h2")
        self.repo.save_package_owner(work_id, owner_cid, source_type="local", job_id="job-35i-own")

        with tempfile.TemporaryDirectory() as tmp_store:
            storage = LocalSimulatedObjectStorage(Path(tmp_store))
            storage.put_json(
                DurableJobStore.manifest_object_key(work_id),
                {"video_id": work_id, "mode": "both", "summary": "Resumen 35I", "segments": []},
            )
            ctx = multiprocessing.get_context("spawn")
            q = ctx.Queue()
            proc = ctx.Process(
                target=_pg_worker_check_cached_ownership,
                args=(self.dsn, self.pepper, tmp_store, work_id, owner_cid, owner_sec, other_cid, other_sec, q),
            )
            proc.start()
            proc.join(timeout=30)
            res = q.get(timeout=5)
            self.assertTrue(res["ok"], f"Error en instancia B: {res}")
            self.assertEqual(res["owner_status"], 200)
            self.assertEqual(res["owner_video_id"], work_id)
            self.assertEqual(res["other_status"], 403)
            self.assertEqual(res["missing_status"], 403)

    def test_03_gemini_quota_multiprocess_race_and_stale_recovery_real_postgres(self) -> None:
        self.repo.apply_migrations()
        scope = f"race35i_{int(time.time() * 1000)}"
        # Dos procesos compiten por 18,000 tokens con un límite diario de 20,000 -> solo UNO puede reservar
        with tempfile.TemporaryDirectory() as tmp:
            barrier = Path(tmp) / "go_quota.flag"
            ctx = multiprocessing.get_context("spawn")
            q = ctx.Queue()
            p1 = ctx.Process(target=_pg_worker_compete_quota, args=(self.dsn, self.pepper, scope, 18_000, 20_000, str(barrier), q))
            p2 = ctx.Process(target=_pg_worker_compete_quota, args=(self.dsn, self.pepper, scope, 18_000, 20_000, str(barrier), q))
            p1.start()
            p2.start()
            time.sleep(0.3)
            barrier.write_text("go", encoding="utf-8")
            p1.join(timeout=30)
            p2.join(timeout=30)
            results = [q.get(timeout=5), q.get(timeout=5)]
            self.assertTrue(all(r["ok"] for r in results), f"Error en carrera de cuota: {results}")
            winners = [r for r in results if r["reserved"]]
            losers = [r for r in results if not r["reserved"]]
            self.assertEqual(len(winners), 1, f"Se esperaba exactamente 1 ganador: {results}")
            self.assertEqual(len(losers), 1)

            # Verificar que la reserva pendiente se recupera tras expiración (reinicio entre reserva y confirmación)
            expired = expire_stale_gemini_reservations(
                max_age_sec=0.0,
                now_ts=time.time() + 60.0,
                state_repository=self.repo,
            )
            self.assertGreaterEqual(expired, 1)
            usage = get_daily_gemini_usage(scope=scope, max_tokens_override=20_000, state_repository=self.repo)
            self.assertEqual(usage["reserved_tokens"], 0)
            self.assertEqual(usage["total_tokens"], 0)

            # Verificar commit + release sobre PostgreSQL real
            res_ok = reserve_gemini_quota(12_000, scope=scope, max_tokens_override=20_000, state_repository=self.repo)
            u_commit = record_gemini_usage(
                prompt_tokens=9_000,
                output_tokens=1_000,
                total_tokens=10_000,
                scope=scope,
                reservation_id=res_ok.reservation_id,
                state_repository=self.repo,
            )
            self.assertEqual(u_commit["total_tokens"], 10_000)
            self.assertEqual(u_commit["reserved_tokens"], 0)
            self.assertEqual(u_commit["requests"], 1)

            # Verificar pool stats reales
            stats = self.repo.connection_stats()
            self.assertLessEqual(stats["active"], stats["max_size"])
            self.assertGreaterEqual(stats["reused"], 1)


if __name__ == "__main__":
    unittest.main()
