"""Pruebas unitarias simuladas, de paridad de contrato, D03 e integración real opcional
para `PostgresStateRepository` (Fase 3.5E).

SEPARACIÓN RIGUROSA:
- Suite 1 (`Phase35EPostgresSimulatedUnitTests`) y Suite 2 (`Phase35EContractParityAndHttpD03Tests`):
  PRUEBAS SIMULADAS mediante un adaptador DB-API 2.0 sobre SQLite temporal que traduce sintaxis
  PostgreSQL (`%s`, `NOW()`, `GREATEST`, `JSONB`, `FOR UPDATE`).
  NO demuestran transacciones concurrentes ni `SELECT ... FOR UPDATE` de PostgreSQL real.
- Suite 3 (`Phase35EPostgresRealIntegrationTests`):
  Solo se ejecuta si existe PostgreSQL local de pruebas (`SONORA_POSTGRES_TEST_DSN` +
  `SONORA_POSTGRES_RUN_REAL_TESTS=1` + driver `psycopg`/`psycopg2`).
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import sqlite3
import sys
import tempfile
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
from src.lease_coordinator import FencingTokenMismatchError, SqliteLeaseCoordinator
from src.postgres_state_repository import (
    PostgresConfig,
    PostgresStateRepository,
    create_state_repository,
)
from src.r2_storage_adapter import R2Config, R2ObjectStorageAdapter
from src.state_repository import (
    CheckpointReference,
    InvalidStateTransitionError,
    LocalStateRepository,
    StateRepository,
    StateRepositoryConfigurationError,
    StateRepositoryError,
    StateRepositoryUnavailableError,
)


# ---------------------------------------------------------------------------
# Simulador DB-API 2.0 para pruebas unitarias (ETIQUETADO EXPLÍCITAMENTE COMO SIMULADO)
# ---------------------------------------------------------------------------

class _PgDeadlockError(Exception):
    sqlstate = "40P01"


class _SimulatedPgCursor:
    def __init__(self, inner: sqlite3.Cursor, fault_injector: dict[str, Any] | None = None) -> None:
        self._inner = inner
        self._faults = fault_injector if fault_injector is not None else {}

    @staticmethod
    def _translate_sql(sql: str) -> str:
        s = sql.strip()
        if s.upper().startswith("SET LOCAL "):
            return "SELECT 1"
        s = re.sub(r"::jsonb", "", s, flags=re.IGNORECASE)
        s = re.sub(r"\bTIMESTAMPTZ\b", "REAL", s, flags=re.IGNORECASE)
        s = re.sub(r"\bJSONB\b", "TEXT", s, flags=re.IGNORECASE)
        s = re.sub(r"\bBIGINT\b", "INTEGER", s, flags=re.IGNORECASE)
        s = re.sub(r"\bBOOLEAN\b", "INTEGER", s, flags=re.IGNORECASE)
        s = re.sub(r"\bTRUE\b", "1", s, flags=re.IGNORECASE)
        s = re.sub(r"\bFALSE\b", "0", s, flags=re.IGNORECASE)
        s = re.sub(r"\bDEFAULT\s+NOW\(\)", "DEFAULT (CAST(strftime('%s','now') AS REAL))", s, flags=re.IGNORECASE)
        s = re.sub(r"\bNOW\(\)", "CAST(strftime('%s','now') AS REAL)", s, flags=re.IGNORECASE)
        s = re.sub(r"\bGREATEST\(", "MAX(", s, flags=re.IGNORECASE)
        s = re.sub(r"\bFOR\s+UPDATE\b", "", s, flags=re.IGNORECASE)
        s = s.replace("%s", "?")
        return s

    @staticmethod
    def _adapt_params(params: Any) -> tuple[Any, ...]:
        if not params:
            return ()
        out: list[Any] = []
        for p in params:
            if hasattr(p, "timestamp"):
                out.append(p.timestamp())
            elif isinstance(p, bool):
                out.append(1 if p else 0)
            else:
                out.append(p)
        return tuple(out)

    def execute(self, sql: str, params: Any = None) -> Any:
        if not sql.strip().upper().startswith("SET LOCAL "):
            if self._faults.get("deadlock_once"):
                self._faults["deadlock_once"] = False
                raise _PgDeadlockError("deadlock detected")
            if self._faults.get("fail_on_substring") and self._faults["fail_on_substring"] in sql:
                raise RuntimeError("simulated SQL failure mid-transaction")
        translated = self._translate_sql(sql)
        return self._inner.execute(translated, self._adapt_params(params))

    def fetchone(self) -> Any:
        return self._inner.fetchone()

    def fetchall(self) -> list[Any]:
        return self._inner.fetchall()

    @property
    def rowcount(self) -> int:
        return self._inner.rowcount

    def close(self) -> None:
        self._inner.close()


class _SimulatedPgConnection:
    def __init__(self, db_path: Path, fault_injector: dict[str, Any] | None = None) -> None:
        self._conn = sqlite3.connect(str(db_path), timeout=15.0)
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._faults = fault_injector

    def cursor(self) -> _SimulatedPgCursor:
        return _SimulatedPgCursor(self._conn.cursor(), self._faults)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


def _make_pg_config() -> PostgresConfig:
    return PostgresConfig(
        dsn="postgresql://sonora_test:SuperSecretPgPass@127.0.0.1:5432/sonorad_test",
        credential_pepper="test-pepper-35e-at-least-8-chars",
        pool_min=1,
        pool_max=4,
        connect_timeout_sec=5,
        statement_timeout_ms=5000,
    )


# ---------------------------------------------------------------------------
# Suite 1: Pruebas unitarias SIMULADAS (22 requisitos de Sección 12)
# ---------------------------------------------------------------------------

class Phase35EPostgresSimulatedUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sonorad_35e_sim_")
        self.root = Path(self._tmp.name)
        self.pg_sim_file = self.root / "pg_sim.sqlite3"
        self.lease_db = self.root / "leases.sqlite3"
        self.faults: dict[str, Any] = {}
        self.leases = SqliteLeaseCoordinator(self.lease_db, default_ttl_sec=120.0)
        self.cfg = _make_pg_config()
        self.repo = PostgresStateRepository(
            self.cfg,
            lease_coordinator=self.leases,
            connection_factory=lambda: _SimulatedPgConnection(self.pg_sim_file, self.faults),
            auto_migrate=True,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_02_17_18_config_redaction_missing_pepper_and_connection_failure(self) -> None:
        """SIMULADA — Escenarios 1, 2, 17, 18: configuración inválida, pepper ausente, fallo conexión, factory."""
        # 1 y 17. Sin pepper -> StateRepositoryConfigurationError (sin fallback de desarrollo)
        with self.assertRaises(StateRepositoryConfigurationError):
            PostgresConfig.from_env({"SONORA_POSTGRES_DSN": "postgresql://u:p@localhost:5432/db"})

        # DSN con esquema inválido
        with self.assertRaises(StateRepositoryConfigurationError):
            PostgresConfig.from_env(
                {"SONORA_POSTGRES_DSN": "mysql://u:p@localhost/db", "SONORA_CREDENTIAL_PEPPER": "valid_pepper_123"}
            )

        # Redacción de secretos en repr/str/summary
        self.assertNotIn("SuperSecretPgPass", repr(self.cfg))
        self.assertNotIn("test-pepper-35e", str(self.cfg))
        self.assertNotIn("SuperSecretPgPass", str(self.cfg.safe_summary()))

        # Factory: presencia de DATABASE_URL o SONORA_POSTGRES_DSN NO activa postgres si SONORA_STATE_BACKEND != postgres
        st = LocalSimulatedObjectStorage(self.root / "st")
        js = DurableJobStore(st)
        repo_default, mode_default = create_state_repository(
            job_store=js,
            lease_coordinator=self.leases,
            env={
                "DATABASE_URL": "postgresql://u:p@localhost/db",
                "SONORA_POSTGRES_DSN": "postgresql://u:p@localhost/db",
                "SONORA_CREDENTIAL_PEPPER": "valid_pepper_123",
            },
        )
        self.assertEqual(mode_default, "local")
        self.assertIsInstance(repo_default, LocalStateRepository)

        # Factory en modo postgres sin pepper falla explícitamente (SIN fallback silencioso a SQLite)
        with self.assertRaises(StateRepositoryConfigurationError):
            create_state_repository(
                job_store=js,
                lease_coordinator=self.leases,
                env={"SONORA_STATE_BACKEND": "postgres", "SONORA_POSTGRES_DSN": "postgresql://u:p@localhost/db"},
            )

        # 2 y 18. Conexión fallida -> StateRepositoryUnavailableError sin filtrar password
        broken_repo = PostgresStateRepository(
            self.cfg,
            lease_coordinator=self.leases,
            connection_factory=lambda: (_ for _ in ()).throw(
                ConnectionError("could not connect postgresql://sonora_test:SuperSecretPgPass@127.0.0.1/db")
            ),
        )
        with self.assertRaises(StateRepositoryUnavailableError) as ctx:
            broken_repo.get_job("any")
        self.assertNotIn("SuperSecretPgPass", str(ctx.exception))

    def test_03_04_migrations_are_versioned_and_idempotent(self) -> None:
        """SIMULADA — Escenarios 3 y 4: inicialización de esquema y migraciones idempotentes."""
        # Segunda ejecución de apply_migrations no re-aplica migración 1
        second_run = self.repo.apply_migrations()
        self.assertEqual(second_run, [])

    def test_05_06_07_08_09_jobs_transitions_terminal_protection_and_rollback(self) -> None:
        """SIMULADA — Escenarios 5, 6, 7, 8, 9 + rollback y reintento deadlock 40P01."""
        rec, created = self.repo.create_job(
            job_id="pg_job_01",
            work_id="w_pg_01",
            owner_id="cli_pg",
            mode="both",
            original_filename="Pelicula.mp4",
            proxy_sha256="a" * 64,
            processing_params={"mode": "both", "extended_ad": False, "general": True, "analysis_fps": 1.0},
        )
        self.assertTrue(created)
        self.assertEqual(rec.state, DurableJobState.CREATED)

        # Deduplicación idempotente por (owner_id, proxy_sha256, config)
        dup, created2 = self.repo.create_job(
            job_id="pg_job_01_dup",
            work_id="w_pg_01_dup",
            owner_id="cli_pg",
            mode="both",
            proxy_sha256="a" * 64,
            processing_params={"mode": "both", "extended_ad": False, "general": True, "analysis_fps": 1.0},
        )
        self.assertFalse(created2)
        self.assertEqual(dup.job_id, "pg_job_01")

        # Transiciones permitidas + reintento automático ante deadlock transitorio (40P01)
        self.faults["deadlock_once"] = True
        rec = self.repo.update_job_state("pg_job_01", DurableJobState.UPLOADED, progress_percent=15)
        self.assertEqual(rec.state, DurableJobState.UPLOADED)
        self.assertGreaterEqual(self.repo.metrics["tx_retries"], 1)

        rec = self.repo.update_job_state("pg_job_01", DurableJobState.QUEUED)
        self.assertEqual(len(self.repo.list_recoverable_jobs()), 1)

        # Rechazo de transición ilegal (QUEUED -> COMPLETED directamente)
        with self.assertRaises(InvalidStateTransitionError):
            self.repo.update_job_state("pg_job_01", DurableJobState.COMPLETED)

        # Conflicto optimista de versión
        with self.assertRaises(OptimisticLockError):
            self.repo.update_job_state("pg_job_01", DurableJobState.ANALYZING, expected_version=999)

        # Protección de estado terminal: CANCELLED no puede pasar a COMPLETED ni ANALYZING
        self.repo.cancel_job("pg_job_01", owner_id="cli_pg")
        with self.assertRaises(InvalidStateTransitionError):
            self.repo.update_job_state("pg_job_01", DurableJobState.COMPLETED)
        with self.assertRaises(InvalidStateTransitionError):
            self.repo.update_job_state("pg_job_01", DurableJobState.ANALYZING)

    def test_10_11_12_13_checkpoints_duplicates_sha256_and_package_owners(self) -> None:
        """SIMULADA — Escenarios 10, 11, 12, 13: checkpoints autoritativos, duplicados, SHA-256, ownership."""
        self.repo.create_job(job_id="pg_cp_01", work_id="w_cp_01", owner_id="owner_A", proxy_sha256="b" * 64)
        self.repo.update_job_state("pg_cp_01", DurableJobState.UPLOADED)
        self.repo.update_job_state("pg_cp_01", DurableJobState.ANALYZING)

        acq1 = self.repo.acquire_job_lease("pg_cp_01", "w-1", ttl_sec=60.0, now_ts=1000.0)
        assert acq1.lease is not None
        ref1 = CheckpointReference(
            block_id="blk_0",
            job_id="pg_cp_01",
            work_id="w_cp_01",
            block_index=0,
            object_key="jobs/pg_cp_01/blocks/blk_0_g1.json",
            fencing_token=1,
            params_fingerprint="m=both",
            proxy_sha256="b" * 64,
            sha256="c" * 64,
        )
        saved = self.repo.commit_checkpoint_reference(ref1, worker_id="w-1", lease_id=acq1.lease.lease_id, now_ts=1001.0)
        self.assertEqual(saved.sha256, "c" * 64)
        # Re-registro idéntico permitido
        saved_dup = self.repo.register_checkpoint(ref1, worker_id="w-1", lease_id=acq1.lease.lease_id, now_ts=1002.0)
        self.assertEqual(saved_dup.block_id, "blk_0")
        got = self.repo.get_checkpoint_reference("pg_cp_01", 0)
        assert got is not None
        self.assertEqual(got.fencing_token, 1)

        # Nuevo worker con token 2; worker antiguo con token 1 es rechazado
        acq2 = self.repo.acquire_job_lease("pg_cp_01", "w-2", ttl_sec=120.0, now_ts=1200.0)
        assert acq2.lease is not None
        with self.assertRaises(FencingTokenMismatchError):
            self.repo.commit_checkpoint_reference(ref1, worker_id="w-1", lease_id=acq1.lease.lease_id, now_ts=1205.0)

        # Propiedad de paquetes
        self.repo.save_package_owner("w_cp_01", "owner_A", source_type="local", job_id="pg_cp_01")
        self.assertTrue(self.repo.authorize_package_access("w_cp_01", "owner_A"))
        self.assertFalse(self.repo.authorize_package_access("w_cp_01", "owner_B"))

    def test_14_15_16_21_d03_credentials_legacy_migration_revocation_and_restart(self) -> None:
        """SIMULADA — Escenarios 14, 15, 16, 21: D03, migración SHA-256 heredada, revocación y reinicio."""
        secret = "sec_android_d03_xyz"
        cred = self.repo.register_client(client_id="inst_d03_01", client_secret=secret, ip_hash="iphash1")
        self.assertEqual(cred.hash_scheme, "hmac-sha256-v1")
        self.assertNotIn(secret, repr(cred))
        self.assertTrue(self.repo.verify_client_credentials("inst_d03_01", secret))
        self.assertFalse(self.repo.verify_client_credentials("inst_d03_01", "wrong_secret"))

        # 15. Migración segura de hash heredado SHA-256 sin invalidar credencial válida
        legacy_secret = "legacy_android_secret_99"
        legacy_hash = hashlib.sha256(legacy_secret.encode("utf-8")).hexdigest()
        imp = self.repo.import_legacy_credential(client_id="inst_legacy_01", legacy_sha256_hash=legacy_hash)
        self.assertEqual(imp.hash_scheme, "sha256-legacy")
        # Rechaza formatos no verificables
        with self.assertRaises(ValueError):
            self.repo.import_legacy_credential(client_id="inst_bad_hash", legacy_sha256_hash="not-a-sha256")
        # Al autenticar con éxito, se actualiza a hmac-sha256-v1 automáticamente preservando client_id
        self.assertTrue(self.repo.verify_client_credentials("inst_legacy_01", legacy_secret))
        self.assertEqual(self.repo.metrics["legacy_hash_migrations"], 1)
        # Sigue autenticando con el nuevo hash HMAC tras reconstruir el repositorio (reinicio)
        restarted = PostgresStateRepository(
            self.cfg,
            lease_coordinator=self.leases,
            connection_factory=lambda: _SimulatedPgConnection(self.pg_sim_file),
        )
        self.assertTrue(restarted.verify_client_credentials("inst_legacy_01", legacy_secret))

        # 16. Revocación persistente tras reinicio
        self.assertTrue(restarted.revoke_client("inst_d03_01"))
        self.assertFalse(restarted.verify_client_credentials("inst_d03_01", secret))
        with self.assertRaises(PermissionError):
            restarted.rotate_client_secret("inst_d03_01", "new_sec")

    def test_19_20_idempotent_quotas_commit_release_and_restart(self) -> None:
        """SIMULADA — Escenarios 19 y 20: reservas idempotentes, liberación y persistencia tras reinicio."""
        r1 = self.repo.reserve_quota("2026-12-31", "server", 10_000, idempotency_key="job_q:b0")
        r2 = self.repo.reserve_quota("2026-12-31", "server", 10_000, idempotency_key="job_q:b0")
        self.assertEqual(r1.reservation_id, r2.reservation_id)
        self.assertEqual(self.repo.get_quota("2026-12-31", "server").reserved_tokens, 10_000)

        # Liberación idempotente tras pérdida de lease / cancelación
        self.assertTrue(self.repo.release_quota(r1.reservation_id))
        self.assertFalse(self.repo.release_quota(r1.reservation_id))
        self.assertEqual(self.repo.get_quota("2026-12-31", "server").reserved_tokens, 0)

        # Reserva y commit real
        r3 = self.repo.reserve_quota("2026-12-31", "server", 4_000, idempotency_key="job_q:b1")
        q_done = self.repo.commit_quota(r3.reservation_id, prompt_tokens=1500, output_tokens=500, total_tokens=2000)
        self.assertEqual(q_done.requests, 1)
        self.assertEqual(q_done.total_tokens, 2000)
        self.assertEqual(q_done.reserved_tokens, 0)


# ---------------------------------------------------------------------------
# Suite 2: Paridad de contrato Local vs Postgres + R2 + HTTP D03 (SIMULADAS)
# ---------------------------------------------------------------------------

class Phase35EContractParityAndHttpD03Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sonorad_35e_parity_")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_22_contract_parity_local_and_postgres_repositories(self) -> None:
        """SIMULADA — Escenario 22: misma interfaz, retornos y semántica entre LocalStateRepository y PostgresStateRepository."""
        st = LocalSimulatedObjectStorage(self.root / "st")
        js = DurableJobStore(st)
        lc_local = SqliteLeaseCoordinator(self.root / "leases_local.sqlite3")
        lc_pg = SqliteLeaseCoordinator(self.root / "leases_pg.sqlite3")
        local_repo: StateRepository = LocalStateRepository(
            js, lc_local, auth_pepper="parity-pepper-123", db_path_provider=self.root / "local_state.sqlite3"
        )
        pg_file = self.root / "pg_parity.sqlite3"
        pg_repo: StateRepository = PostgresStateRepository(
            _make_pg_config(),
            lease_coordinator=lc_pg,
            connection_factory=lambda: _SimulatedPgConnection(pg_file),
            auto_migrate=True,
        )

        for idx, repo in enumerate((local_repo, pg_repo)):
            jid = f"parity_job_{idx}"
            rec, created = repo.create_job(job_id=jid, work_id=f"w_{idx}", owner_id="cli_p", proxy_sha256=f"{idx}" * 64)
            self.assertTrue(created)
            self.assertEqual(rec.state, DurableJobState.CREATED)
            repo.update_job_state(jid, DurableJobState.UPLOADED)
            repo.update_job_state(jid, DurableJobState.QUEUED)
            repo.save_package_owner(f"w_{idx}", "cli_p", job_id=jid)
            self.assertTrue(repo.authorize_package_access(f"w_{idx}", "cli_p"))
            repo.register_client(client_id=f"c_{idx}", client_secret="sec_p")
            self.assertTrue(repo.verify_client_credentials(f"c_{idx}", "sec_p"))
            res = repo.reserve_quota("2026-12-31", "server", 1000, idempotency_key=f"k_{idx}")
            self.assertTrue(repo.release_quota(res.reservation_id))

    def test_http_d03_endpoints_in_postgres_mode_and_503_on_outage(self) -> None:
        """SIMULADA — Verifica /auth/register, _authenticate_verified_client y 503 sin generar nuevo client_id."""
        pg_file = self.root / "pg_http.sqlite3"
        leases = SqliteLeaseCoordinator(self.root / "leases_http.sqlite3")
        pg_repo = PostgresStateRepository(
            _make_pg_config(),
            lease_coordinator=leases,
            connection_factory=lambda: _SimulatedPgConnection(pg_file),
            auto_migrate=True,
        )
        with (
            patch.object(srv, "_STATE_REPOSITORY", pg_repo),
            patch.object(srv, "_STATE_BACKEND", "postgres"),
            patch.object(srv, "_STARTUP_COMPLETED", True),
        ):
            client = TestClient(srv.app)
            reg = client.post("/auth/register")
            self.assertEqual(reg.status_code, 200, reg.text)
            data = reg.json()
            cid, csec = data["client_id"], data["client_secret"]
            # Verifica que la credencial se validó en PostgresStateRepository
            self.assertTrue(pg_repo.verify_client_credentials(cid, csec))

            # Simular indisponibilidad del repositorio -> HTTP 503 (NO 401 ni auto-registro)
            with patch.object(
                pg_repo,
                "verify_client_credentials",
                side_effect=StateRepositoryUnavailableError("PostgreSQL caído"),
            ):
                r503 = client.get(
                    "/jobs/nonexistent",
                    headers={"X-Client-Id": cid, "Authorization": f"Bearer {csec}"},
                )
                self.assertEqual(r503.status_code, 503)


# ---------------------------------------------------------------------------
# Suite 3: Integración REAL con PostgreSQL local (SOLO si está configurado)
# ---------------------------------------------------------------------------

def _real_postgres_tests_enabled() -> bool:
    if (os.getenv("SONORA_POSTGRES_RUN_REAL_TESTS") or "").strip() != "1":
        return False
    has_dsn = bool((os.getenv("SONORA_POSTGRES_TEST_DSN") or os.getenv("SONORA_POSTGRES_DSN") or "").strip())
    has_driver = bool(importlib.util.find_spec("psycopg") or importlib.util.find_spec("psycopg2"))
    return has_dsn and has_driver


@unittest.skipUnless(
    _real_postgres_tests_enabled(),
    "PostgreSQL local de pruebas o driver psycopg/psycopg2 no disponible (SONORA_POSTGRES_RUN_REAL_TESTS=1).",
)
class Phase35EPostgresRealIntegrationTests(unittest.TestCase):
    """Escenarios reales contra PostgreSQL local aislado (omitida si no hay servidor/driver)."""

    def test_real_postgres_smoke_isolated_schema(self) -> None:
        dsn = (os.getenv("SONORA_POSTGRES_TEST_DSN") or os.getenv("SONORA_POSTGRES_DSN") or "").strip()
        cfg = PostgresConfig(
            dsn=dsn,
            credential_pepper=(os.getenv("SONORA_CREDENTIAL_PEPPER") or "local-test-pepper-35e").strip(),
        )
        repo = PostgresStateRepository(cfg, auto_migrate=True)
        rec, _ = repo.create_job(job_id="real_pg_smoke_1", work_id="w_real_1", owner_id="cli_real")
        self.assertEqual(rec.job_id, "real_pg_smoke_1")


if __name__ == "__main__":
    unittest.main()
