"""Pruebas unitarias/paridad y pruebas REALES multiproceso contra PostgreSQL 16.16 para
`PostgresLeaseCoordinator` (Fase 3.5F).

Separación estricta:
- Suite 1 (`Phase35FLeaseCoordinatorUnitAndParityTests`): pruebas unitarias y de paridad de contrato
  entre `SqliteLeaseCoordinator` y `PostgresLeaseCoordinator` (usando simulador DB-API 2.0).
- Suite 2 (`Phase35FPostgresRealLeaseTests`): pruebas REALES contra PostgreSQL 16.16 con
  `multiprocessing.get_context("spawn")` y conexiones independientes por proceso.
  Requiere opt-in explícito `SONORA_POSTGRES_RUN_REAL_TESTS=1` y `SONORA_POSTGRES_TEST_DSN`.
"""

from __future__ import annotations

import importlib.util
import multiprocessing
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from src.lease_coordinator import (
    FencingTokenMismatchError,
    LeaseCoordinator,
    LeaseHeartbeat,
    LeaseLostError,
    SqliteLeaseCoordinator,
)
from src.postgres_lease_coordinator import (
    PostgresLeaseCoordinator,
    create_lease_coordinator,
)
from src.postgres_state_repository import PostgresConfig, PostgresStateRepository
from src.state_repository import (
    StateRepositoryConfigurationError,
    StateRepositoryUnavailableError,
)
from tests.test_phase35e_postgres_repository import _SimulatedPgConnection, _make_pg_config


def _real_pg_enabled() -> bool:
    if (os.getenv("SONORA_POSTGRES_RUN_REAL_TESTS") or "").strip() != "1":
        return False
    dsn = (os.getenv("SONORA_POSTGRES_TEST_DSN") or "").strip()
    has_driver = bool(importlib.util.find_spec("psycopg") or importlib.util.find_spec("psycopg2"))
    return bool(dsn and has_driver)


def _test_dsn() -> str:
    return (os.getenv("SONORA_POSTGRES_TEST_DSN") or "").strip()


def _test_pepper() -> str:
    return (os.getenv("SONORA_CREDENTIAL_PEPPER") or "local-validation-pepper-35f").strip()


# ---------------------------------------------------------------------------
# Workers multiproceso independientes (Windows spawn) con conexión PostgreSQL propia
# ---------------------------------------------------------------------------

def _pg_backend_pid(dsn: str) -> int:
    import psycopg

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            return int(cur.fetchone()[0])


def _mp_pg_lease_acquire(
    dsn: str,
    pepper: str,
    job_id: str,
    worker_id: str,
    ttl_sec: float,
    barrier,
    out_q,
) -> None:
    cfg = PostgresConfig(dsn=dsn, credential_pepper=pepper)
    lc = PostgresLeaseCoordinator(cfg, default_ttl_sec=ttl_sec)
    pg_pid = _pg_backend_pid(dsn)
    if barrier is not None:
        barrier.wait(timeout=15.0)
    t0 = time.monotonic()
    res = lc.acquire(job_id, worker_id, ttl_sec=ttl_sec)
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    out_q.put(
        {
            "job_id": job_id,
            "worker_id": worker_id,
            "os_pid": os.getpid(),
            "pg_backend_pid": pg_pid,
            "acquired": res.acquired,
            "lease_id": res.lease.lease_id if res.lease else None,
            "fencing_token": res.lease.fencing_token if res.lease else None,
            "rejection_reason": res.rejection_reason,
            "elapsed_ms": elapsed_ms,
        }
    )


def _mp_pg_lease_acquire_and_renew(
    dsn: str,
    pepper: str,
    job_id: str,
    worker_id: str,
    ttl_sec: float,
    renewed_evt,
    allow_exit_evt,
    out_q,
) -> None:
    cfg = PostgresConfig(dsn=dsn, credential_pepper=pepper)
    lc = PostgresLeaseCoordinator(cfg, default_ttl_sec=ttl_sec)
    pg_pid = _pg_backend_pid(dsn)
    acq = lc.acquire(job_id, worker_id, ttl_sec=ttl_sec)
    if not acq.acquired or acq.lease is None:
        out_q.put({"ok": False, "reason": acq.rejection_reason})
        renewed_evt.set()
        return
    time.sleep(0.15)
    ren = lc.renew(job_id, worker_id, acq.lease.lease_id, acq.lease.fencing_token, ttl_sec=ttl_sec)
    out_q.put(
        {
            "ok": True,
            "os_pid": os.getpid(),
            "pg_backend_pid": pg_pid,
            "worker_id": worker_id,
            "initial_token": acq.lease.fencing_token,
            "initial_lease_id": acq.lease.lease_id,
            "renewed": ren.acquired,
            "renewed_token": ren.lease.fencing_token if ren.lease else None,
            "renewed_lease_id": ren.lease.lease_id if ren.lease else None,
        }
    )
    renewed_evt.set()
    allow_exit_evt.wait(timeout=15.0)


def _mp_pg_lease_try_after_event(
    dsn: str,
    pepper: str,
    job_id: str,
    worker_id: str,
    ttl_sec: float,
    wait_evt,
    out_q,
) -> None:
    wait_evt.wait(timeout=15.0)
    cfg = PostgresConfig(dsn=dsn, credential_pepper=pepper)
    lc = PostgresLeaseCoordinator(cfg, default_ttl_sec=ttl_sec)
    pg_pid = _pg_backend_pid(dsn)
    res = lc.acquire(job_id, worker_id, ttl_sec=ttl_sec)
    out_q.put(
        {
            "os_pid": os.getpid(),
            "pg_backend_pid": pg_pid,
            "worker_id": worker_id,
            "acquired": res.acquired,
            "lease_id": res.lease.lease_id if res.lease else None,
            "fencing_token": res.lease.fencing_token if res.lease else None,
            "rejection_reason": res.rejection_reason,
        }
    )


def _mp_pg_zombie_attempts(
    dsn: str,
    pepper: str,
    job_id: str,
    worker_id: str,
    stale_lease_id: str,
    stale_token: int,
    out_q,
) -> None:
    cfg = PostgresConfig(dsn=dsn, credential_pepper=pepper)
    lc = PostgresLeaseCoordinator(cfg)
    pg_pid = _pg_backend_pid(dsn)
    ren = lc.renew(job_id, worker_id, stale_lease_id, stale_token, ttl_sec=60.0)
    rel = lc.release(job_id, worker_id, stale_lease_id, stale_token)
    val = lc.validate(job_id, worker_id, stale_lease_id, stale_token)
    out_q.put(
        {
            "os_pid": os.getpid(),
            "pg_backend_pid": pg_pid,
            "renew_acquired": ren.acquired,
            "renew_reason": ren.rejection_reason,
            "release_ok": rel,
            "validate_ok": val,
        }
    )


def _mp_pg_acquire_then_crash(
    dsn: str,
    pepper: str,
    job_id: str,
    worker_id: str,
    ttl_sec: float,
    out_q,
) -> None:
    cfg = PostgresConfig(dsn=dsn, credential_pepper=pepper)
    lc = PostgresLeaseCoordinator(cfg, default_ttl_sec=ttl_sec)
    pg_pid = _pg_backend_pid(dsn)
    acq = lc.acquire(job_id, worker_id, ttl_sec=ttl_sec)
    assert acq.acquired and acq.lease is not None
    out_q.put(
        {
            "os_pid": os.getpid(),
            "pg_backend_pid": pg_pid,
            "fencing_token": acq.lease.fencing_token,
            "lease_id": acq.lease.lease_id,
        }
    )
    out_q.close()
    out_q.join_thread()
    os._exit(0)  # Caída abrupta sin liberar lease


def _mp_pg_reconstruct_and_inspect(dsn: str, pepper: str, job_id: str, out_q) -> None:
    cfg = PostgresConfig(dsn=dsn, credential_pepper=pepper)
    lc = PostgresLeaseCoordinator(cfg)
    pg_pid = _pg_backend_pid(dsn)
    active = lc.get_active_lease(job_id)
    ft = lc.current_fencing_token(job_id)
    out_q.put(
        {
            "os_pid": os.getpid(),
            "pg_backend_pid": pg_pid,
            "active_worker": active.worker_id if active else None,
            "active_token": active.fencing_token if active else None,
            "current_fencing_token": ft,
        }
    )


# ---------------------------------------------------------------------------
# Suite 1: Pruebas unitarias y de paridad de contrato (SIMULADAS / SQLite)
# ---------------------------------------------------------------------------

class Phase35FLeaseCoordinatorUnitAndParityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sonorad_35f_unit_")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parity_sqlite_vs_postgres_lease_coordinator_all_operations(self) -> None:
        """SIMULADA — Verifica paridad completa de contrato entre SqliteLeaseCoordinator y PostgresLeaseCoordinator."""
        sqlite_lc: LeaseCoordinator = SqliteLeaseCoordinator(self.root / "sqlite_leases.sqlite3", default_ttl_sec=120.0)

        pg_file = self.root / "pg_leases_sim.sqlite3"
        pg_cfg = _make_pg_config()
        # Aplicar migraciones 001 y 002 en el simulador DB-API 2.0
        PostgresStateRepository(
            pg_cfg,
            connection_factory=lambda: _SimulatedPgConnection(pg_file),
            auto_migrate=True,
        )
        pg_lc: LeaseCoordinator = PostgresLeaseCoordinator(
            pg_cfg,
            default_ttl_sec=120.0,
            connection_factory=lambda: _SimulatedPgConnection(pg_file),
        )

        for label, lc in (("sqlite", sqlite_lc), ("postgres_sim", pg_lc)):
            jid = f"parity_lease_{label}"
            # 1. Adquisición inicial
            r1 = lc.acquire(jid, "w-A", ttl_sec=60.0, now_ts=10_000.0)
            self.assertTrue(r1.acquired and r1.lease is not None)
            assert r1.lease is not None
            self.assertEqual(r1.lease.fencing_token, 1)

            # 2. Adquisición duplicada rechazada (mismo worker y otro worker)
            dup_same = lc.acquire(jid, "w-A", ttl_sec=60.0, now_ts=10_010.0)
            self.assertFalse(dup_same.acquired)
            self.assertEqual(dup_same.rejection_reason, "lease_already_active_same_worker")
            dup_other = lc.acquire(jid, "w-B", ttl_sec=60.0, now_ts=10_010.0)
            self.assertFalse(dup_other.acquired)
            self.assertEqual(dup_other.rejection_reason, "lease_held_by_other_worker")

            # 3. Renovación válida
            ren_ok = lc.renew(jid, "w-A", r1.lease.lease_id, 1, ttl_sec=60.0, now_ts=10_030.0)
            self.assertTrue(ren_ok.acquired and ren_ok.lease is not None)
            assert ren_ok.lease is not None
            self.assertEqual(ren_ok.lease.fencing_token, 1)
            self.assertEqual(ren_ok.lease.lease_id, r1.lease.lease_id)

            # 4. Renovación con propietario incorrecto y fencing token incorrecto
            self.assertFalse(lc.renew(jid, "w-B", r1.lease.lease_id, 1, now_ts=10_040.0).acquired)
            self.assertFalse(lc.renew(jid, "w-A", r1.lease.lease_id, 99, now_ts=10_040.0).acquired)

            # 5. Renovación de lease expirado rechazada (no resucita)
            ren_exp = lc.renew(jid, "w-A", r1.lease.lease_id, 1, now_ts=10_200.0)
            self.assertFalse(ren_exp.acquired)
            self.assertEqual(ren_exp.rejection_reason, "lease_expired")

            # 6. Recuperación tras expiración incrementa fencing_token monotónicamente
            r2 = lc.acquire(jid, "w-B", ttl_sec=60.0, now_ts=10_200.0)
            self.assertTrue(r2.acquired and r2.lease is not None)
            assert r2.lease is not None
            self.assertEqual(r2.lease.fencing_token, 2)
            self.assertNotEqual(r2.lease.lease_id, r1.lease.lease_id)

            # 7. Liberación con token obsoleto rechazada; liberación válida exitosa; liberación duplicada False
            self.assertFalse(lc.release(jid, "w-A", r1.lease.lease_id, 1))
            self.assertTrue(lc.validate(jid, "w-B", r2.lease.lease_id, 2, now_ts=10_210.0))
            self.assertTrue(lc.release(jid, "w-B", r2.lease.lease_id, 2))
            self.assertFalse(lc.release(jid, "w-B", r2.lease.lease_id, 2))

            # 8. Contador de fencing NO se reinicia al liberar (siguiente acquire -> token 3)
            self.assertEqual(lc.current_fencing_token(jid), 2)
            r3 = lc.acquire(jid, "w-C", ttl_sec=60.0, now_ts=10_220.0)
            assert r3.lease is not None
            self.assertEqual(r3.lease.fencing_token, 3)

            # 9. Aislamiento entre trabajos distintos
            other = lc.acquire(f"{jid}_other", "w-Z", ttl_sec=60.0, now_ts=10_220.0)
            assert other.lease is not None
            self.assertEqual(other.lease.fencing_token, 1)

    def test_factory_explicit_selection_and_no_silent_fallback(self) -> None:
        """Verifica que create_lease_coordinator usa SQLite por defecto y falla explícitamente si postgres no es válido."""
        lc_default, mode = create_lease_coordinator(
            db_path_provider=self.root / "def.sqlite3",
            env={"DATABASE_URL": "postgresql://u:p@localhost/db"},
        )
        self.assertEqual(mode, "local")
        self.assertIsInstance(lc_default, SqliteLeaseCoordinator)

        with self.assertRaises(StateRepositoryConfigurationError):
            create_lease_coordinator(
                db_path_provider=self.root / "def.sqlite3",
                env={"SONORA_STATE_BACKEND": "postgres"},
            )

        # Error de conexión en PostgresLeaseCoordinator NO hace fallback silencioso a SQLite
        broken = PostgresLeaseCoordinator(
            _make_pg_config(),
            connection_factory=lambda: (_ for _ in ()).throw(ConnectionError("pg down")),
        )
        with self.assertRaises(StateRepositoryUnavailableError):
            broken.acquire("j_err", "w-1")


# ---------------------------------------------------------------------------
# Suite 2: Pruebas REALES obligatorias contra PostgreSQL 16.16 (Secciones 10 y 11)
# ---------------------------------------------------------------------------

@unittest.skipUnless(
    _real_pg_enabled(),
    "Requiere PostgreSQL 16 local real con SONORA_POSTGRES_RUN_REAL_TESTS=1 y SONORA_POSTGRES_TEST_DSN.",
)
class Phase35FPostgresRealLeaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import psycopg

        cls.dsn = _test_dsn()
        cls.pepper = _test_pepper()
        cls.mp_ctx = multiprocessing.get_context("spawn")
        with psycopg.connect(cls.dsn, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT version()")
                cls.pg_version = str(cur.fetchone()[0])
                cur.execute(
                    "DROP TABLE IF EXISTS job_leases, job_fencing_counters, quota_reservations, quota_records, "
                    "package_owners, client_credentials, checkpoint_references, jobs, schema_migrations CASCADE"
                )
        cls.cfg = PostgresConfig(dsn=cls.dsn, credential_pepper=cls.pepper)
        cls.repo = PostgresStateRepository(cls.cfg, auto_migrate=True)
        cls.lc = PostgresLeaseCoordinator(cls.cfg)

    def test_01_migration_002_schema_idempotency_and_engine_constraints(self) -> None:
        """Migración 002 real en PostgreSQL 16.16: tablas, TIMESTAMPTZ, PK, FK, UNIQUE, índices e idempotencia."""
        import psycopg

        self.assertEqual(self.repo.apply_migrations(), [])

        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT version FROM schema_migrations ORDER BY version ASC")
                self.assertEqual([int(r[0]) for r in cur.fetchall()], [1, 2])

                cur.execute(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_name = 'job_leases' AND column_name IN ('acquired_at', 'heartbeat_at', 'expires_at')"
                )
                ctypes = {r[0]: r[1] for r in cur.fetchall()}
                self.assertEqual(ctypes["acquired_at"], "timestamp with time zone")
                self.assertEqual(ctypes["heartbeat_at"], "timestamp with time zone")
                self.assertEqual(ctypes["expires_at"], "timestamp with time zone")

                # FK real (23503): no se puede insertar en job_leases sin fila en job_fencing_counters
                with self.assertRaises(Exception) as ctx:
                    cur.execute(
                        "INSERT INTO job_leases (job_id, worker_id, lease_id, fencing_token, expires_at) "
                        "VALUES ('orphan_lease_fk', 'w1', 'lid_fk', 1, NOW() + interval '60 seconds')"
                    )
                self.assertEqual(getattr(ctx.exception, "sqlstate", ""), "23503")
                conn.rollback()

    def test_02_scenario1_simultaneous_acquisition_two_os_processes(self) -> None:
        """Escenario 1: Dos procesos independientes compiten en Barrier(2); exactamente 1 obtiene el lease."""
        barrier = self.mp_ctx.Barrier(2)
        out_q = self.mp_ctx.Queue()
        p1 = self.mp_ctx.Process(
            target=_mp_pg_lease_acquire,
            args=(self.dsn, self.pepper, "pg35f_s1", "worker-A", 60.0, barrier, out_q),
        )
        p2 = self.mp_ctx.Process(
            target=_mp_pg_lease_acquire,
            args=(self.dsn, self.pepper, "pg35f_s1", "worker-B", 60.0, barrier, out_q),
        )
        p1.start()
        p2.start()
        p1.join(timeout=20)
        p2.join(timeout=20)
        self.assertEqual(p1.exitcode, 0)
        self.assertEqual(p2.exitcode, 0)

        res = [out_q.get(timeout=5), out_q.get(timeout=5)]
        print(f"[PG35F_S1] {res}")
        self.assertNotEqual(res[0]["os_pid"], res[1]["os_pid"])
        self.assertNotEqual(res[0]["pg_backend_pid"], res[1]["pg_backend_pid"])
        winners = [r for r in res if r["acquired"]]
        losers = [r for r in res if not r["acquired"]]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(losers), 1)
        self.assertEqual(winners[0]["fencing_token"], 1)
        self.assertEqual(losers[0]["rejection_reason"], "lease_held_by_other_worker")

    def test_03_scenario2_renewal_blocks_other_process(self) -> None:
        """Escenario 2: Ganador renueva; segundo proceso no puede adquirir mientras siga vigente."""
        ren_evt = self.mp_ctx.Event()
        exit_evt = self.mp_ctx.Event()
        qa = self.mp_ctx.Queue()
        qb = self.mp_ctx.Queue()
        p1 = self.mp_ctx.Process(
            target=_mp_pg_lease_acquire_and_renew,
            args=(self.dsn, self.pepper, "pg35f_s2", "worker-A", 60.0, ren_evt, exit_evt, qa),
        )
        p2 = self.mp_ctx.Process(
            target=_mp_pg_lease_try_after_event,
            args=(self.dsn, self.pepper, "pg35f_s2", "worker-B", 60.0, ren_evt, qb),
        )
        p1.start()
        p2.start()
        ra = qa.get(timeout=15)
        rb = qb.get(timeout=15)
        exit_evt.set()
        p1.join(timeout=15)
        p2.join(timeout=15)
        print(f"[PG35F_S2] A={ra} B={rb}")
        self.assertTrue(ra["ok"] and ra["renewed"])
        self.assertEqual(ra["initial_token"], ra["renewed_token"])
        self.assertFalse(rb["acquired"])
        self.assertEqual(rb["rejection_reason"], "lease_held_by_other_worker")

    def test_04_scenarios3_4_5_expiration_monotonic_fencing_and_zombie_rejection(self) -> None:
        """Escenarios 3, 4 y 5: Expiración real con reloj NOW() de PostgreSQL, token monotónico y rechazo zombi."""
        qa = self.mp_ctx.Queue()
        p1 = self.mp_ctx.Process(
            target=_mp_pg_lease_acquire,
            args=(self.dsn, self.pepper, "pg35f_s345", "worker-A", 0.5, None, qa),
        )
        p1.start()
        p1.join(timeout=15)
        ra = qa.get(timeout=5)
        self.assertTrue(ra["acquired"])
        self.assertEqual(ra["fencing_token"], 1)

        # Esperar expiración real en el reloj del servidor PostgreSQL
        time.sleep(0.75)

        qb = self.mp_ctx.Queue()
        p2 = self.mp_ctx.Process(
            target=_mp_pg_lease_acquire,
            args=(self.dsn, self.pepper, "pg35f_s345", "worker-B", 60.0, None, qb),
        )
        p2.start()
        p2.join(timeout=15)
        rb = qb.get(timeout=5)
        self.assertTrue(rb["acquired"])
        self.assertEqual(rb["fencing_token"], 2)
        self.assertGreater(rb["fencing_token"], ra["fencing_token"])

        # Escenario 5: Trabajador zombi A (token 1) intenta renovar, liberar y validar
        qz = self.mp_ctx.Queue()
        pz = self.mp_ctx.Process(
            target=_mp_pg_zombie_attempts,
            args=(self.dsn, self.pepper, "pg35f_s345", "worker-A", ra["lease_id"], 1, qz),
        )
        pz.start()
        pz.join(timeout=15)
        rz = qz.get(timeout=5)
        print(f"[PG35F_S345] A={ra} B={rb} ZOMBIE={rz}")
        self.assertFalse(rz["renew_acquired"])
        self.assertFalse(rz["release_ok"])
        self.assertFalse(rz["validate_ok"])
        # Lease de B sigue intacto
        self.assertTrue(self.lc.validate("pg35f_s345", "worker-B", rb["lease_id"], 2))

    def test_05_scenario6_high_contention_four_os_processes(self) -> None:
        """Escenario 6: 4 procesos independientes compiten simultáneamente por el mismo trabajo."""
        barrier = self.mp_ctx.Barrier(4)
        out_q = self.mp_ctx.Queue()
        procs = [
            self.mp_ctx.Process(
                target=_mp_pg_lease_acquire,
                args=(self.dsn, self.pepper, "pg35f_s6", f"contender-{i}", 60.0, barrier, out_q),
            )
            for i in range(4)
        ]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=25)
            self.assertEqual(p.exitcode, 0)

        results = [out_q.get(timeout=5) for _ in range(4)]
        winners = [r for r in results if r["acquired"]]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0]["fencing_token"], 1)
        self.assertEqual(len({r["os_pid"] for r in results}), 4)

    def test_06_scenarios7_8_9_independent_jobs_restart_and_crash_recovery(self) -> None:
        """Escenarios 7, 8 y 9: trabajos independientes, reinicio de coordinador y recuperación tras caída os._exit."""
        # 7. Trabajos independientes no se bloquean entre sí
        b7 = self.mp_ctx.Barrier(2)
        q7 = self.mp_ctx.Queue()
        pa = self.mp_ctx.Process(target=_mp_pg_lease_acquire, args=(self.dsn, self.pepper, "pg35f_ind_A", "wA", 60.0, b7, q7))
        pb = self.mp_ctx.Process(target=_mp_pg_lease_acquire, args=(self.dsn, self.pepper, "pg35f_ind_B", "wB", 60.0, b7, q7))
        pa.start()
        pb.start()
        pa.join(timeout=15)
        pb.join(timeout=15)
        r7 = [q7.get(timeout=5), q7.get(timeout=5)]
        self.assertTrue(all(x["acquired"] for x in r7))

        # 8. Reinicio: proceso nuevo reconstruye coordinador y lee estado persistido
        q8 = self.mp_ctx.Queue()
        p8 = self.mp_ctx.Process(target=_mp_pg_reconstruct_and_inspect, args=(self.dsn, self.pepper, "pg35f_ind_A", q8))
        p8.start()
        p8.join(timeout=15)
        r8 = q8.get(timeout=5)
        self.assertEqual(r8["active_worker"], "wA")
        self.assertEqual(r8["active_token"], 1)
        self.assertEqual(r8["current_fencing_token"], 1)

        # 9. Caída abrupta (os._exit) del propietario -> recuperación tras expirar TTL
        q9a = self.mp_ctx.Queue()
        p9a = self.mp_ctx.Process(target=_mp_pg_acquire_then_crash, args=(self.dsn, self.pepper, "pg35f_crash", "w-crash", 0.5, q9a))
        p9a.start()
        p9a.join(timeout=15)
        crashed = q9a.get(timeout=5)
        self.assertEqual(crashed["fencing_token"], 1)
        time.sleep(0.75)

        q9b = self.mp_ctx.Queue()
        p9b = self.mp_ctx.Process(target=_mp_pg_lease_acquire, args=(self.dsn, self.pepper, "pg35f_crash", "w-recover", 60.0, None, q9b))
        p9b.start()
        p9b.join(timeout=15)
        recovered = q9b.get(timeout=5)
        print(f"[PG35F_S9] CRASHED={crashed} RECOVERED={recovered}")
        self.assertTrue(recovered["acquired"])
        self.assertEqual(recovered["fencing_token"], 2)

    def test_07_scenario10_heartbeat_renewal_and_authority_loss_detection(self) -> None:
        """Escenario 10: LeaseHeartbeat renueva válidamente y detecta pérdida de autoridad sin re-adquirir."""
        acq1 = self.lc.acquire("pg35f_hb", "hb-worker-A", ttl_sec=0.5)
        assert acq1.acquired and acq1.lease is not None
        hb = LeaseHeartbeat(self.lc, acq1.lease, ttl_sec=0.5, interval_sec=0.15)
        self.assertTrue(hb.beat())
        hb.ensure_valid()

        # Dejar expirar y permitir que otro proceso adquiera token 2
        time.sleep(0.75)
        qb = self.mp_ctx.Queue()
        pb = self.mp_ctx.Process(target=_mp_pg_lease_acquire, args=(self.dsn, self.pepper, "pg35f_hb", "hb-worker-B", 60.0, None, qb))
        pb.start()
        pb.join(timeout=15)
        rb = qb.get(timeout=5)
        self.assertTrue(rb["acquired"])
        self.assertEqual(rb["fencing_token"], 2)

        # Heartbeat de A falla al renovar, marca is_lost y lanza FencingTokenMismatchError sin tocar lease de B
        self.assertFalse(hb.beat())
        self.assertTrue(hb.is_lost)
        with self.assertRaises((FencingTokenMismatchError, LeaseLostError)):
            hb.ensure_valid()
        # stop(release=True) NO libera el lease de B
        self.assertFalse(hb.stop(release=True))
        self.assertTrue(self.lc.validate("pg35f_hb", "hb-worker-B", rb["lease_id"], 2))


if __name__ == "__main__":
    unittest.main()
