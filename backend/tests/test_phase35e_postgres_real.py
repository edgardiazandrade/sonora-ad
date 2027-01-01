"""Suite de Validación Técnica Real contra PostgreSQL Local (Post-Fase 3.5E).

IMPORTANTE:
- Requiere opt-in explícito: `SONORA_POSTGRES_RUN_REAL_TESTS=1` y `SONORA_POSTGRES_TEST_DSN`.
- Se ejecuta exclusivamente contra una base de datos local de pruebas aislada
  (ej. `sonorad_phase35e_validation`). Jamás se conecta a producción, Render ni R2 real.
- Nunca imprime contraseñas, DSN completos ni peppers.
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

from fastapi.testclient import TestClient

import server as srv
from src.checkpoint_manager import BlockSpec, GeminiCheckpointManager
from src.durable_storage import (
    DurableJobState,
    DurableJobStore,
    LocalSimulatedObjectStorage,
    OptimisticLockError,
)
from src.lease_coordinator import SqliteLeaseCoordinator
from src.postgres_state_repository import PostgresConfig, PostgresStateRepository
from src.state_repository import (
    CheckpointReference,
    InvalidStateTransitionError,
    StateRepositoryConfigurationError,
    StateRepositoryError,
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
    return (os.getenv("SONORA_CREDENTIAL_PEPPER") or "local-validation-pepper-35e").strip()


# ---------------------------------------------------------------------------
# Workers multiproceso independientes (Windows spawn) con conexiones PG propias
# ---------------------------------------------------------------------------

def _mp_pg_select_for_update_holder(
    dsn: str,
    job_id: str,
    lock_acquired_evt,
    out_q,
) -> None:
    import psycopg

    conn = psycopg.connect(dsn, autocommit=False)
    try:
        cur = conn.cursor()
        cur.execute("SELECT pg_backend_pid()")
        pg_pid = int(cur.fetchone()[0])
        cur.execute("SELECT progress_message FROM jobs WHERE job_id = %s FOR UPDATE", (job_id,))
        before = str(cur.fetchone()[0])
        lock_acquired_evt.set()
        time.sleep(0.55)
        cur.execute(
            "UPDATE jobs SET progress_message = %s, version = version + 1, updated_at = NOW() WHERE job_id = %s",
            ("updated_by_A", job_id),
        )
        conn.commit()
        commit_ts = time.monotonic()
        out_q.put(
            {
                "role": "A",
                "os_pid": os.getpid(),
                "pg_backend_pid": pg_pid,
                "before": before,
                "commit_ts": commit_ts,
            }
        )
    finally:
        conn.close()


def _mp_pg_select_for_update_waiter(
    dsn: str,
    job_id: str,
    lock_acquired_evt,
    out_q,
) -> None:
    import psycopg

    lock_acquired_evt.wait(timeout=15.0)
    conn = psycopg.connect(dsn, autocommit=False)
    try:
        cur = conn.cursor()
        cur.execute("SELECT pg_backend_pid()")
        pg_pid = int(cur.fetchone()[0])
        t_start = time.monotonic()
        cur.execute("SELECT progress_message FROM jobs WHERE job_id = %s FOR UPDATE", (job_id,))
        seen_after_wait = str(cur.fetchone()[0])
        t_acquired = time.monotonic()
        cur.execute(
            "UPDATE jobs SET progress_message = %s, version = version + 1, updated_at = NOW() WHERE job_id = %s",
            (f"{seen_after_wait}->updated_by_B", job_id),
        )
        conn.commit()
        out_q.put(
            {
                "role": "B",
                "os_pid": os.getpid(),
                "pg_backend_pid": pg_pid,
                "wait_ms": int((t_acquired - t_start) * 1000),
                "seen_after_wait": seen_after_wait,
                "acquired_ts": t_acquired,
            }
        )
    finally:
        conn.close()


def _mp_pg_concurrent_reserve(
    dsn: str,
    pepper: str,
    day: str,
    scope: str,
    tokens: int,
    idem_key: str | None,
    barrier,
    out_q,
) -> None:
    cfg = PostgresConfig(dsn=dsn, credential_pepper=pepper)
    repo = PostgresStateRepository(cfg)
    barrier.wait(timeout=15.0)
    try:
        res = repo.reserve_quota(day, scope, tokens, idempotency_key=idem_key)
        out_q.put({"os_pid": os.getpid(), "ok": True, "reservation_id": res.reservation_id})
    except Exception as exc:
        out_q.put({"os_pid": os.getpid(), "ok": False, "error_type": type(exc).__name__, "error": str(exc)})


def _mp_pg_verify_after_restart(
    dsn: str,
    pepper: str,
    job_id: str,
    client_valid: str,
    secret_valid: str,
    client_revoked: str,
    secret_revoked: str,
    day: str,
    scope: str,
    out_q,
) -> None:
    cfg = PostgresConfig(dsn=dsn, credential_pepper=pepper)
    repo = PostgresStateRepository(cfg)
    job = repo.get_job(job_id)
    refs = repo.list_checkpoint_references(job_id)
    valid_ok = repo.verify_client_credentials(client_valid, secret_valid)
    revoked_ok = repo.verify_client_credentials(client_revoked, secret_revoked)
    quota = repo.get_quota(day, scope)
    out_q.put(
        {
            "os_pid": os.getpid(),
            "job_exists": job is not None,
            "job_state": job.state.value if job else None,
            "ref_count": len(refs),
            "valid_ok": valid_ok,
            "revoked_ok": revoked_ok,
            "quota_reserved": quota.reserved_tokens,
        }
    )


def _mp_pg_deadlock_worker(
    dsn: str,
    first_job: str,
    second_job: str,
    barrier,
    out_q,
) -> None:
    import psycopg

    conn = psycopg.connect(dsn, autocommit=False)
    try:
        cur = conn.cursor()
        cur.execute("SELECT job_id FROM jobs WHERE job_id = %s FOR UPDATE", (first_job,))
        barrier.wait(timeout=15.0)
        try:
            cur.execute("SELECT job_id FROM jobs WHERE job_id = %s FOR UPDATE", (second_job,))
            conn.commit()
            out_q.put({"os_pid": os.getpid(), "deadlock": False, "sqlstate": ""})
        except Exception as exc:
            conn.rollback()
            out_q.put(
                {
                    "os_pid": os.getpid(),
                    "deadlock": getattr(exc, "sqlstate", "") == "40P01",
                    "sqlstate": str(getattr(exc, "sqlstate", "")),
                }
            )
    finally:
        conn.close()


@unittest.skipUnless(
    _real_pg_enabled(),
    "Requiere PostgreSQL local real con SONORA_POSTGRES_RUN_REAL_TESTS=1 y SONORA_POSTGRES_TEST_DSN.",
)
class Phase35ERealPostgreSQLValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import psycopg

        cls.dsn = _test_dsn()
        cls.pepper = _test_pepper()
        cls.mp_ctx = multiprocessing.get_context("spawn")
        # Limpiar todas las tablas de la base de pruebas exclusiva antes de iniciar
        with psycopg.connect(cls.dsn, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT version()")
                cls.pg_version = str(cur.fetchone()[0])
                cur.execute(
                    "DROP TABLE IF EXISTS job_leases, job_fencing_counters, quota_reservations, quota_records, "
                    "package_owners, client_credentials, checkpoint_references, jobs, schema_migrations CASCADE"
                )
        cls.cfg = PostgresConfig(dsn=cls.dsn, credential_pepper=cls.pepper)
        cls.repo = PostgresStateRepository(cls.cfg, auto_migrate=False)

    def setUp(self) -> None:
        self.repo.apply_migrations()

    def test_01_section6_real_migrations_types_constraints_and_idempotency(self) -> None:
        """SECCIÓN 6: Migración real 001, tipos JSONB/TIMESTAMPTZ, FKs, UNIQUE, índices e idempotencia."""
        import psycopg

        # Segunda ejecución debe ser idempotente (sin re-aplicar versión 1)
        second = self.repo.apply_migrations()
        self.assertEqual(second, [])

        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT version, name FROM schema_migrations ORDER BY version ASC")
                migs = cur.fetchall()
                versions = [int(r[0]) for r in migs]
                self.assertIn(1, versions)
                self.assertEqual(len(versions), len(set(versions)))

                cur.execute(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
                )
                tables = {r[0] for r in cur.fetchall()}
                expected_tables = {
                    "schema_migrations",
                    "jobs",
                    "checkpoint_references",
                    "client_credentials",
                    "package_owners",
                    "quota_records",
                    "quota_reservations",
                }
                self.assertTrue(expected_tables.issubset(tables), f"Faltan tablas: {expected_tables - tables}")

                # Verificar tipos reales JSONB y TIMESTAMPTZ
                cur.execute(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_name = 'jobs' AND column_name IN ('processing_params', 'planned_blocks', 'created_at', 'updated_at')"
                )
                col_types = {r[0]: r[1] for r in cur.fetchall()}
                self.assertEqual(col_types["processing_params"], "jsonb")
                self.assertEqual(col_types["planned_blocks"], "jsonb")
                self.assertEqual(col_types["created_at"], "timestamp with time zone")
                self.assertEqual(col_types["updated_at"], "timestamp with time zone")

                # Verificar índices creados
                cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
                indexes = {r[0] for r in cur.fetchall()}
                self.assertIn("idx_jobs_state", indexes)
                self.assertIn("idx_jobs_dedup", indexes)
                self.assertIn("idx_checkpoint_refs_job", indexes)
                self.assertIn("idx_client_credentials_revoked", indexes)

    def test_02_section7_real_transactions_commit_rollback_atomicity_and_optimistic_lock(self) -> None:
        """SECCIÓN 7: Commit, Rollback, Atomicidad entre dos tablas, estado terminal y expected_version."""
        import psycopg

        # A. Commit + nueva conexión
        rec, created = self.repo.create_job(job_id="pg_real_tx_1", work_id="w_tx_1", owner_id="cli_tx")
        self.assertTrue(created)
        fresh_repo = PostgresStateRepository(self.cfg)
        got = fresh_repo.get_job("pg_real_tx_1")
        self.assertIsNotNone(got)
        assert got is not None
        self.assertEqual(got.job_id, "pg_real_tx_1")

        # B y C. Rollback y atomicidad entre 2 tablas (jobs + package_owners)
        with psycopg.connect(self.dsn, autocommit=False) as c1:
            with c1.cursor() as cur:
                cur.execute(
                    "INSERT INTO jobs (job_id, work_id, owner_id, state) VALUES (%s, %s, %s, %s)",
                    ("pg_real_rollback_1", "w_rb_1", "cli_rb", "CREATED"),
                )
                cur.execute(
                    "INSERT INTO package_owners (work_id, owner_id) VALUES (%s, %s)",
                    ("w_rb_1", "cli_rb"),
                )
                # Fallo deliberado -> rollback
                c1.rollback()
        self.assertIsNone(fresh_repo.get_job("pg_real_rollback_1"))
        self.assertIsNone(fresh_repo.get_package_owner("w_rb_1"))

        # E. Control optimista expected_version
        rec_v2 = self.repo.update_job_state("pg_real_tx_1", DurableJobState.UPLOADED, expected_version=1)
        self.assertEqual(rec_v2.version, 2)
        with self.assertRaises(OptimisticLockError):
            self.repo.update_job_state("pg_real_tx_1", DurableJobState.QUEUED, expected_version=1)

        # D. Protección de estado terminal
        self.repo.cancel_job("pg_real_tx_1", owner_id="cli_tx")
        with self.assertRaises(InvalidStateTransitionError):
            self.repo.update_job_state("pg_real_tx_1", DurableJobState.COMPLETED)

    def test_03_section8_real_select_for_update_two_os_processes(self) -> None:
        """SECCIÓN 8: SELECT ... FOR UPDATE real con dos procesos independientes y backend PIDs distintos."""
        self.repo.create_job(job_id="pg_real_sfu_1", work_id="w_sfu_1", owner_id="cli_sfu")
        lock_evt = self.mp_ctx.Event()
        out_q = self.mp_ctx.Queue()

        p_a = self.mp_ctx.Process(
            target=_mp_pg_select_for_update_holder,
            args=(self.dsn, "pg_real_sfu_1", lock_evt, out_q),
        )
        p_b = self.mp_ctx.Process(
            target=_mp_pg_select_for_update_waiter,
            args=(self.dsn, "pg_real_sfu_1", lock_evt, out_q),
        )
        p_a.start()
        p_b.start()
        p_a.join(timeout=20)
        p_b.join(timeout=20)
        self.assertEqual(p_a.exitcode, 0)
        self.assertEqual(p_b.exitcode, 0)

        results = {r["role"]: r for r in [out_q.get(timeout=5), out_q.get(timeout=5)]}
        a, b = results["A"], results["B"]
        print(
            f"[REAL_PG_SFU] A(os_pid={a['os_pid']}, pg_pid={a['pg_backend_pid']}) "
            f"B(os_pid={b['os_pid']}, pg_pid={b['pg_backend_pid']}, wait_ms={b['wait_ms']}, seen={b['seen_after_wait']})"
        )
        self.assertNotEqual(a["os_pid"], b["os_pid"])
        self.assertNotEqual(a["pg_backend_pid"], b["pg_backend_pid"])
        self.assertGreaterEqual(b["wait_ms"], 350, "Proceso B debió bloquearse esperando el COMMIT de A")
        self.assertEqual(b["seen_after_wait"], "updated_by_A")
        final_job = self.repo.get_job("pg_real_sfu_1")
        assert final_job is not None
        self.assertEqual(final_job.progress_message, "updated_by_A->updated_by_B")

    def test_04_section9_concurrent_quota_reservations_idempotency_and_limits(self) -> None:
        """SECCIÓN 9: Reservas concurrentes en dos procesos (misma idempotency_key, capacidad límite, release, commit)."""
        import psycopg

        day = "2026-12-31"
        scope_idem = "real_idem_scope"
        barrier = self.mp_ctx.Barrier(2)
        q1 = self.mp_ctx.Queue()
        p1 = self.mp_ctx.Process(
            target=_mp_pg_concurrent_reserve,
            args=(self.dsn, self.pepper, day, scope_idem, 5000, "idem-concurrent-key-1", barrier, q1),
        )
        p2 = self.mp_ctx.Process(
            target=_mp_pg_concurrent_reserve,
            args=(self.dsn, self.pepper, day, scope_idem, 5000, "idem-concurrent-key-1", barrier, q1),
        )
        p1.start()
        p2.start()
        p1.join(timeout=20)
        p2.join(timeout=20)
        r1, r2 = q1.get(timeout=5), q1.get(timeout=5)
        self.assertTrue(r1["ok"], r1)
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(r1["reservation_id"], r2["reservation_id"])
        self.assertEqual(self.repo.get_quota(day, scope_idem).reserved_tokens, 5000)

        # Escenario 3: Capacidad ajustada (max_tokens = 6000) y 2 procesos piden 4000 con claves distintas -> solo 1 gana
        scope_cap = "real_cap_scope"
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO quota_records (day, scope, max_tokens, max_requests, updated_at) "
                    "VALUES (%s, %s, 6000, 10, NOW()) ON CONFLICT (day, scope) DO UPDATE SET max_tokens = 6000, reserved_tokens = 0",
                    (day, scope_cap),
                )
        b2 = self.mp_ctx.Barrier(2)
        q2 = self.mp_ctx.Queue()
        p3 = self.mp_ctx.Process(
            target=_mp_pg_concurrent_reserve,
            args=(self.dsn, self.pepper, day, scope_cap, 4000, "cap-k1", b2, q2),
        )
        p4 = self.mp_ctx.Process(
            target=_mp_pg_concurrent_reserve,
            args=(self.dsn, self.pepper, day, scope_cap, 4000, "cap-k2", b2, q2),
        )
        p3.start()
        p4.start()
        p3.join(timeout=20)
        p4.join(timeout=20)
        c1, c2 = q2.get(timeout=5), q2.get(timeout=5)
        winners = [x for x in (c1, c2) if x["ok"]]
        losers = [x for x in (c1, c2) if not x["ok"]]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(losers), 1)
        self.assertLessEqual(self.repo.get_quota(day, scope_cap).reserved_tokens, 6000)

        # Escenario 4 y 5: Doble release no duplica capacidad ni baja de 0; commit descuenta reserved y suma real
        self.assertTrue(self.repo.release_quota(winners[0]["reservation_id"]))
        self.assertFalse(self.repo.release_quota(winners[0]["reservation_id"]))
        self.assertEqual(self.repo.get_quota(day, scope_cap).reserved_tokens, 0)

        res_c = self.repo.reserve_quota(day, scope_cap, 2000, idempotency_key="cap-commit")
        q_done = self.repo.commit_quota(res_c.reservation_id, prompt_tokens=700, output_tokens=300, total_tokens=1000)
        self.assertEqual(q_done.reserved_tokens, 0)
        self.assertEqual(q_done.total_tokens, 1000)
        self.assertEqual(q_done.requests, 1)

    def test_05_section10_real_postgres_integrity_constraints(self) -> None:
        """SECCIÓN 10: Restricciones reales en motor PostgreSQL (23503 FK, 23505 UNIQUE/PK, 23502 NOT NULL)."""
        import psycopg

        def _expect_sqlstate(sql: str, params: tuple[Any, ...], expected_state: str) -> None:
            with psycopg.connect(self.dsn, autocommit=False) as conn:
                with conn.cursor() as cur:
                    with self.assertRaises(Exception) as ctx:
                        cur.execute(sql, params)
                    self.assertEqual(getattr(ctx.exception, "sqlstate", ""), expected_state)
                    conn.rollback()

        # 1. FK checkpoint para trabajo inexistente -> 23503
        _expect_sqlstate(
            "INSERT INTO checkpoint_references (job_id, block_index, block_id, work_id, object_key, fencing_token, generation) "
            "VALUES (%s, 0, 'b0', 'w0', 'k0', 1, 1)",
            ("nonexistent_job_fk",),
            "23503",
        )
        # 2. FK reserva sin quota_records -> 23503
        _expect_sqlstate(
            "INSERT INTO quota_reservations (reservation_id, day, scope, estimated_tokens) VALUES (%s, %s, %s, 100)",
            ("res_no_parent", "2099-01-01", "no_scope"),
            "23503",
        )
        # 3. PK duplicada en client_credentials -> 23505
        self.repo.register_client(client_id="dup_cred_1", client_secret="sec_dup_1")
        _expect_sqlstate(
            "INSERT INTO client_credentials (client_id, secret_hash) VALUES (%s, %s)",
            ("dup_cred_1", "h" * 64),
            "23505",
        )
        # 4. PK duplicada en package_owners -> 23505
        self.repo.save_package_owner("dup_work_1", "owner_1")
        _expect_sqlstate(
            "INSERT INTO package_owners (work_id, owner_id) VALUES (%s, %s)",
            ("dup_work_1", "owner_2"),
            "23505",
        )
        # 5. UNIQUE idempotency_key duplicada -> 23505
        self.repo.reserve_quota("2026-12-31", "uniq_scope", 100, idempotency_key="uniq_idem_pg")
        _expect_sqlstate(
            "INSERT INTO quota_reservations (reservation_id, idempotency_key, day, scope, estimated_tokens) "
            "VALUES ('res_dup_idem', 'uniq_idem_pg', '2026-12-31', 'uniq_scope', 100)",
            (),
            "23505",
        )
        # 6. NOT NULL violation -> 23502
        _expect_sqlstate(
            "INSERT INTO jobs (job_id, work_id, owner_id, state) VALUES (%s, NULL, %s, %s)",
            ("job_null_work", "o1", "CREATED"),
            "23502",
        )

    def test_06_section11_12_13_real_d03_checkpoints_and_cross_process_restart(self) -> None:
        """SECCIONES 11, 12 y 13: D03 (legacy upgrade + revocación + pepper + 503), checkpoints R2-free y reinicio entre procesos."""
        import psycopg

        # 11A. Credencial heredada SHA-256 -> migración segura a HMAC-SHA256 v1
        legacy_sec = "fict_legacy_secret_real_pg"
        legacy_hash = hashlib.sha256(legacy_sec.encode("utf-8")).hexdigest()
        self.repo.import_legacy_credential(client_id="inst_real_legacy", legacy_sha256_hash=legacy_hash)
        self.assertFalse(self.repo.verify_client_credentials("inst_real_legacy", "wrong"))
        self.assertTrue(self.repo.verify_client_credentials("inst_real_legacy", legacy_sec))

        # Verificar en BD real que el secreto en claro NO existe y que el hash fue promovido a hmac-sha256-v1
        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT secret_hash, hash_scheme FROM client_credentials WHERE client_id = %s", ("inst_real_legacy",))
                sh, scheme = cur.fetchone()
                self.assertEqual(scheme, "hmac-sha256-v1")
                self.assertNotIn(legacy_sec, sh)

        # 11B y 11C. Credencial nueva + credencial revocada
        self.repo.register_client(client_id="inst_real_rev", client_secret="sec_rev_real")
        self.assertTrue(self.repo.revoke_client("inst_real_rev"))

        # 11D. Pepper distinto rechaza autenticación; pepper corto/ausente falla configuración
        wrong_pepper_repo = PostgresStateRepository(PostgresConfig(dsn=self.dsn, credential_pepper="different-pepper-value"))
        self.assertFalse(wrong_pepper_repo.verify_client_credentials("inst_real_legacy", legacy_sec))
        with self.assertRaises(StateRepositoryConfigurationError):
            PostgresConfig(dsn=self.dsn, credential_pepper="short").validated()

        # 11E. Indisponibilidad -> HTTP 503 sin generar client_id ni cambiar a SQLite
        with (
            patch.object(srv, "_STATE_REPOSITORY", self.repo),
            patch.object(srv, "_STATE_BACKEND", "postgres"),
            patch.object(srv, "_STARTUP_COMPLETED", True),
            patch.object(self.repo, "verify_client_credentials", side_effect=StateRepositoryUnavailableError("pg down")),
        ):
            client = TestClient(srv.app)
            r503 = client.get("/jobs/x", headers={"X-Client-Id": "inst_real_legacy", "Authorization": f"Bearer {legacy_sec}"})
            self.assertEqual(r503.status_code, 503)

        # 12. Checkpoints con almacenamiento local simulado (0 R2) + objeto huérfano rechazado
        with tempfile.TemporaryDirectory(prefix="sonorad_35e_real_cp_") as td:
            root = Path(td)
            st = LocalSimulatedObjectStorage(root / "st")
            js = DurableJobStore(st)
            lc = SqliteLeaseCoordinator(root / "leases.sqlite3")
            repo_cp = PostgresStateRepository(self.cfg, lease_coordinator=lc)
            cm = GeminiCheckpointManager(st, js, state_repository=repo_cp, lease_coordinator=lc)

            proxy = b"\x00\x00\x00\x18ftypmp42" + (b"P" * 1024)
            psha = hashlib.sha256(proxy).hexdigest()
            repo_cp.create_job(job_id="pg_real_cp_1", work_id="w_cp_real", owner_id="inst_real_legacy", proxy_sha256=psha)
            js.create_or_get_job(job_id="pg_real_cp_1", work_id="w_cp_real", owner_id="inst_real_legacy", proxy_sha256=psha)
            js.save_proxy("pg_real_cp_1", proxy)
            repo_cp.update_job_state("pg_real_cp_1", DurableJobState.UPLOADED)
            repo_cp.update_job_state("pg_real_cp_1", DurableJobState.ANALYZING)

            acq = repo_cp.acquire_job_lease("pg_real_cp_1", "w-real", ttl_sec=120.0, now_ts=1000.0)
            assert acq.lease is not None
            job = repo_cp.get_job("pg_real_cp_1")
            assert job is not None
            cm.commit_block_result(
                job=job,
                spec=BlockSpec(block_index=0, start_sec=0.0, end_sec=240.0),
                model_used="gemini-sim",
                result_json={"segments": [{"type": "ad", "start_sec": 1.0, "end_sec": 2.0, "text": "real pg"}], "summary": "ok"},
                params_fingerprint="m=both",
                worker_id="w-real",
                require_job_lease=True,
                lease_id=acq.lease.lease_id,
                fencing_token=1,
                now_ts=1001.0,
            )
            # Objeto físico huérfano sin registro SQL -> rechazado
            orphan_key = cm.block_object_key("pg_real_cp_1", "orphan_blk", fencing_token=1)
            st.put_json(
                orphan_key,
                {
                    "block_id": "orphan_blk",
                    "job_id": "pg_real_cp_1",
                    "work_id": "w_cp_real",
                    "proxy_sha256": psha,
                    "params_fingerprint": "m=both",
                    "block_index": 1,
                    "start_sec": 240.0,
                    "end_sec": 480.0,
                    "model_used": "gemini-sim",
                    "validation_status": "VALID",
                    "result_json": {"segments": [{"type": "ad", "start_sec": 241.0, "end_sec": 242.0, "text": "orphan"}]},
                    "fencing_token": 1,
                },
            )
            loaded = cm.load_valid_completed_blocks("pg_real_cp_1", psha, "m=both")
            self.assertEqual(sorted(loaded.keys()), [0])

        # 13. Recuperación desde otro proceso Python independiente (sin objetos compartidos)
        self.repo.reserve_quota("2026-12-31", "restart_scope", 3333, idempotency_key="restart-res-1")
        q_res = self.mp_ctx.Queue()
        p_check = self.mp_ctx.Process(
            target=_mp_pg_verify_after_restart,
            args=(
                self.dsn,
                self.pepper,
                "pg_real_cp_1",
                "inst_real_legacy",
                legacy_sec,
                "inst_real_rev",
                "sec_rev_real",
                "2026-12-31",
                "restart_scope",
                q_res,
            ),
        )
        p_check.start()
        p_check.join(timeout=20)
        self.assertEqual(p_check.exitcode, 0)
        info = q_res.get(timeout=5)
        self.assertNotEqual(info["os_pid"], os.getpid())
        self.assertTrue(info["job_exists"])
        self.assertEqual(info["ref_count"], 1)
        self.assertTrue(info["valid_ok"])
        self.assertFalse(info["revoked_ok"])
        self.assertEqual(info["quota_reserved"], 3333)

    def test_07_section14_real_deadlock_40P01_and_statement_timeout_57014(self) -> None:
        """SECCIÓN 14: Deadlock controlado real (40P01) entre dos procesos y query_canceled (57014)."""
        import psycopg

        self.repo.create_job(job_id="pg_dl_1", work_id="w_dl_1", owner_id="cli_dl")
        self.repo.create_job(job_id="pg_dl_2", work_id="w_dl_2", owner_id="cli_dl")
        barrier = self.mp_ctx.Barrier(2)
        out_q = self.mp_ctx.Queue()
        p1 = self.mp_ctx.Process(target=_mp_pg_deadlock_worker, args=(self.dsn, "pg_dl_1", "pg_dl_2", barrier, out_q))
        p2 = self.mp_ctx.Process(target=_mp_pg_deadlock_worker, args=(self.dsn, "pg_dl_2", "pg_dl_1", barrier, out_q))
        p1.start()
        p2.start()
        p1.join(timeout=20)
        p2.join(timeout=20)
        r1, r2 = out_q.get(timeout=5), out_q.get(timeout=5)
        self.assertTrue(r1["deadlock"] or r2["deadlock"], f"Se esperaba 40P01 en uno de los procesos: {r1}, {r2}")

        # 57014 query_canceled real
        with psycopg.connect(self.dsn, autocommit=False) as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = 100")
                with self.assertRaises(Exception) as ctx:
                    cur.execute("SELECT pg_sleep(1)")
                self.assertEqual(getattr(ctx.exception, "sqlstate", ""), "57014")
                conn.rollback()


if __name__ == "__main__":
    unittest.main()
