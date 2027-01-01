"""Pruebas Fase 3.6C.5: migración de autenticación SQLite -> PostgreSQL y protección contra revocación."""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from src.durable_storage import DurableJobStore, LocalSimulatedObjectStorage
from src.postgres_lease_coordinator import PostgresLeaseCoordinator
from src.postgres_state_repository import PostgresConfig, PostgresStateRepository
from src.state_repository import LocalStateRepository, StateRepositoryUnavailableError


def _real_pg_enabled() -> bool:
    if (os.getenv("SONORA_POSTGRES_RUN_REAL_TESTS") or "").strip() != "1":
        return False
    dsn = (os.getenv("SONORA_POSTGRES_TEST_DSN") or "").strip()
    has_driver = bool(importlib.util.find_spec("psycopg") or importlib.util.find_spec("psycopg2"))
    return bool(dsn and has_driver)


def _test_dsn() -> str:
    return (os.getenv("SONORA_POSTGRES_TEST_DSN") or "").strip()


def _test_pepper() -> str:
    return (os.getenv("SONORA_CREDENTIAL_PEPPER") or "local-validation-pepper-36c5").strip()


class TestPhase36C5LocalAuthStatus(unittest.TestCase):
    def test_local_repository_auth_statuses(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sonorad_36c5_local_") as td:
            st = LocalSimulatedObjectStorage(Path(td) / "st")
            repo = LocalStateRepository(DurableJobStore(st), auth_pepper="local-pepper-36c5")
            repo.register_client(client_id="cli_ok", client_secret="sec_ok")
            repo.register_client(client_id="cli_rev", client_secret="sec_rev")
            repo.revoke_client("cli_rev")
            repo.register_client(client_id="cli_exp", client_secret="sec_exp", expires_at=time.time() - 10.0)

            self.assertEqual(repo.verify_client_credentials_status("cli_ok", "sec_ok"), "ok")
            self.assertEqual(repo.verify_client_credentials_status("cli_missing", "sec_any"), "not_found")
            self.assertEqual(repo.verify_client_credentials_status("cli_rev", "sec_rev"), "revoked")
            self.assertEqual(repo.verify_client_credentials_status("cli_exp", "sec_exp"), "expired")
            self.assertEqual(repo.verify_client_credentials_status("cli_ok", "wrong_secret"), "invalid_secret")


@unittest.skipUnless(
    _real_pg_enabled(),
    "Requiere SONORA_POSTGRES_RUN_REAL_TESTS=1 y SONORA_POSTGRES_TEST_DSN con PostgreSQL real.",
)
class TestPhase36C5PostgresAuthMigration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import psycopg

        cls.dsn = _test_dsn()
        cls.pepper = _test_pepper()
        cls.cfg = PostgresConfig(dsn=cls.dsn, credential_pepper=cls.pepper)
        with psycopg.connect(cls.dsn, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DROP TABLE IF EXISTS job_leases, job_fencing_counters, quota_reservations, quota_records, "
                    "package_owners, client_credentials, checkpoint_references, jobs, schema_migrations CASCADE"
                )
        cls.leases = PostgresLeaseCoordinator(cls.cfg)
        cls.repo = PostgresStateRepository(cls.cfg, lease_coordinator=cls.leases)
        cls.repo.apply_migrations()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.repo.close()
        cls.leases.close()

    def test_postgres_http_auth_statuses_preserve_revocation_and_allow_migration_renewal(self) -> None:
        import server as srv
        from fastapi.testclient import TestClient

        self.repo.register_client(client_id="pg_ok", client_secret="sec_pg_ok")
        self.repo.register_client(client_id="pg_rev", client_secret="sec_pg_rev")
        self.repo.revoke_client("pg_rev")
        self.repo.register_client(client_id="pg_exp", client_secret="sec_pg_exp", expires_at=time.time() - 5.0)

        with (
            patch.object(srv, "_STATE_REPOSITORY", self.repo),
            patch.object(srv, "_LEASE_COORDINATOR", self.leases),
            patch.object(srv, "_STATE_BACKEND", "postgres"),
            patch.object(srv, "_STARTUP_COMPLETED", True),
        ):
            client = TestClient(srv.app)
            # 1) Credencial inexistente tras migración SQLite -> PostgreSQL: único 401 renovable
            r_missing = client.get(
                "/jobs/does_not_exist",
                headers={"X-Client-Id": "sqlite_old_client", "Authorization": "Bearer old_secret"},
            )
            self.assertEqual(r_missing.status_code, 401)
            self.assertEqual(r_missing.json().get("detail"), "Credencial de cliente no reconocida.")

            # 2) Credencial inexistente en POST /jobs/upload: mismo detail exacto
            r_up_missing = client.post(
                "/jobs/upload",
                headers={
                    "X-Client-Id": "sqlite_old_client",
                    "Authorization": "Bearer old_secret",
                    "Content-Type": "application/octet-stream",
                },
                params={"mode": "both", "filename": "ep.mp4"},
                content=b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"X" * 1200),
            )
            self.assertEqual(r_up_missing.status_code, 401)
            self.assertEqual(r_up_missing.json().get("detail"), "Credencial de cliente no reconocida.")

            # 3) Credencial revocada: NO debe devolver 'no reconocida' (jamás permitir auto-renovación)
            r_rev = client.get(
                "/jobs/does_not_exist",
                headers={"X-Client-Id": "pg_rev", "Authorization": "Bearer sec_pg_rev"},
            )
            self.assertEqual(r_rev.status_code, 401)
            self.assertEqual(r_rev.json().get("detail"), "Credencial de cliente revocada.")

            r_up_rev = client.post(
                "/jobs/upload",
                headers={
                    "X-Client-Id": "pg_rev",
                    "Authorization": "Bearer sec_pg_rev",
                    "Content-Type": "application/octet-stream",
                },
                params={"mode": "both", "filename": "ep.mp4"},
                content=b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"X" * 1200),
            )
            self.assertEqual(r_up_rev.status_code, 401)
            self.assertEqual(r_up_rev.json().get("detail"), "Credencial de cliente revocada.")

            # 4) Secreto inválido: NO debe devolver 'no reconocida'
            r_bad = client.get(
                "/jobs/does_not_exist",
                headers={"X-Client-Id": "pg_ok", "Authorization": "Bearer wrong_secret"},
            )
            self.assertEqual(r_bad.status_code, 401)
            self.assertEqual(r_bad.json().get("detail"), "Credencial de cliente inválida.")

            # 5) Credencial expirada: NO debe devolver 'no reconocida'
            r_exp = client.get(
                "/jobs/does_not_exist",
                headers={"X-Client-Id": "pg_exp", "Authorization": "Bearer sec_pg_exp"},
            )
            self.assertEqual(r_exp.status_code, 401)
            self.assertEqual(r_exp.json().get("detail"), "Credencial de cliente expirada.")

            # 6) Credencial válida: supera autenticación (404 por job inexistente)
            r_ok = client.get(
                "/jobs/does_not_exist",
                headers={"X-Client-Id": "pg_ok", "Authorization": "Bearer sec_pg_ok"},
            )
            self.assertEqual(r_ok.status_code, 404)

            # 7) Indisponibilidad de PostgreSQL -> HTTP 503 (NO 401 ni auto-registro)
            with patch.object(
                self.repo,
                "verify_client_credentials",
                side_effect=StateRepositoryUnavailableError("pg down"),
            ):
                r_503 = client.get(
                    "/jobs/does_not_exist",
                    headers={"X-Client-Id": "pg_ok", "Authorization": "Bearer sec_pg_ok"},
                )
                self.assertEqual(r_503.status_code, 503)


if __name__ == "__main__":
    unittest.main()
