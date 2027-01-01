"""Pruebas unitarias, de integración con arquitectura SonorAD y de integración real opcional para
R2ObjectStorageAdapter (Fase 3.5D).

Separación estricta:
- Suite 1 (`Phase35DR2AdapterUnitTests`): 100 % simulada con cliente S3/R2 en memoria (0 red externa).
- Suite 2 (`Phase35DR2SonoradArchitectureTests`): Integración de R2ObjectStorageAdapter (simulado)
  con StateRepository, SqliteLeaseCoordinator y GeminiCheckpointManager (0 red externa).
- Suite 3 (`Phase35DR2RealIntegrationTests`): Solo se ejecuta si existen credenciales explícitas
  de bucket de pruebas (`SONORA_R2_*`) y `SONORA_R2_RUN_REAL_TESTS=1`. Usa prefijo exclusivo
  `sonorad-phase35d-tests/{execution_id}/` y limpia todos sus objetos al terminar.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from src.checkpoint_manager import BlockSpec, GeminiCheckpointManager
from src.durable_storage import (
    CorruptStoredObjectError,
    DurableJobState,
    DurableJobStore,
    LocalSimulatedObjectStorage,
    ObjectStorageAdapter,
    StorageAuthenticationError,
    StorageConfigurationError,
    StorageIntegrityError,
    StoragePermissionError,
    StorageTransientError,
    StorageUploadError,
)
from src.lease_coordinator import FencingTokenMismatchError, SqliteLeaseCoordinator
from src.r2_storage_adapter import (
    R2Config,
    R2ObjectStorageAdapter,
    create_object_storage_adapter,
)
from src.state_repository import LocalStateRepository


# ---------------------------------------------------------------------------
# Cliente S3/R2 simulado realista (con paginación, multipart, streams cerrables y fallos inyectables)
# ---------------------------------------------------------------------------

class _FakeClientError(Exception):
    def __init__(self, code: str, status: int, message: str = "") -> None:
        super().__init__(message or code)
        self.response = {
            "Error": {"Code": code, "Message": message or code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


class _TrackableStream:
    """Envuelve BytesIO y registra si `close()` fue invocado."""

    def __init__(self, data: bytes, tracker: list[bool]) -> None:
        self._bio = io.BytesIO(data)
        self._tracker = tracker
        self.closed = False

    def read(self, n: int = -1) -> bytes:
        return self._bio.read(n)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._tracker.append(True)
            self._bio.close()


class _FakeS3Client:
    def __init__(self, *, valid_bucket: str = "sonorad-test-bucket", page_size: int = 3) -> None:
        self.valid_bucket = valid_bucket
        self.page_size = page_size
        self.objects: dict[str, dict[str, Any]] = {}
        self.multipart_uploads: dict[str, dict[str, Any]] = {}
        self.aborted_uploads: list[str] = []
        self.closed_streams: list[bool] = []
        self.injected_errors: dict[str, list[Exception]] = {}
        self.call_counts: dict[str, int] = {}

    def inject_error(self, op: str, exc: Exception, times: int = 1) -> None:
        self.injected_errors.setdefault(op, []).extend([exc] * times)

    def _check_op(self, op: str, bucket: str) -> None:
        self.call_counts[op] = self.call_counts.get(op, 0) + 1
        if bucket != self.valid_bucket:
            raise _FakeClientError("NoSuchBucket", 404, f"Bucket '{bucket}' no existe")
        errs = self.injected_errors.get(op)
        if errs:
            raise errs.pop(0)

    def put_object(
        self,
        *,
        Bucket: str,
        Key: str,
        Body: Any,
        ContentType: str = "application/octet-stream",
        Metadata: dict[str, str] | None = None,
        ContentLength: int | None = None,
    ) -> dict[str, Any]:
        self._check_op("put_object", Bucket)
        data = Body.read() if hasattr(Body, "read") else bytes(Body)
        etag = hashlib.md5(data).hexdigest()
        self.objects[Key] = {
            "Body": data,
            "ContentType": ContentType,
            "Metadata": dict(Metadata or {}),
            "ETag": f'"{etag}"',
            "LastModified": dt.datetime.now(dt.timezone.utc),
        }
        return {"ETag": f'"{etag}"'}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self._check_op("get_object", Bucket)
        obj = self.objects.get(Key)
        if obj is None:
            raise _FakeClientError("NoSuchKey", 404, f"Key '{Key}' not found")
        return {
            "Body": _TrackableStream(obj["Body"], self.closed_streams),
            "ContentLength": len(obj["Body"]),
            "ContentType": obj["ContentType"],
            "Metadata": dict(obj["Metadata"]),
            "ETag": obj["ETag"],
            "LastModified": obj["LastModified"],
        }

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self._check_op("head_object", Bucket)
        obj = self.objects.get(Key)
        if obj is None:
            raise _FakeClientError("404", 404, "Not Found")
        return {
            "ContentLength": len(obj["Body"]),
            "ContentType": obj["ContentType"],
            "Metadata": dict(obj["Metadata"]),
            "ETag": obj["ETag"],
            "LastModified": obj["LastModified"],
        }

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self._check_op("delete_object", Bucket)
        self.objects.pop(Key, None)
        return {"ResponseMetadata": {"HTTPStatusCode": 204}}

    def list_objects_v2(
        self,
        *,
        Bucket: str,
        Prefix: str = "",
        ContinuationToken: str | None = None,
    ) -> dict[str, Any]:
        self._check_op("list_objects_v2", Bucket)
        matching = sorted(k for k in self.objects.keys() if not Prefix or k.startswith(Prefix))
        start = int(ContinuationToken) if ContinuationToken else 0
        page = matching[start : start + self.page_size]
        next_start = start + len(page)
        truncated = next_start < len(matching)
        resp: dict[str, Any] = {
            "Contents": [{"Key": k, "Size": len(self.objects[k]["Body"])} for k in page],
            "IsTruncated": truncated,
        }
        if truncated:
            resp["NextContinuationToken"] = str(next_start)
        return resp

    def create_multipart_upload(
        self,
        *,
        Bucket: str,
        Key: str,
        ContentType: str = "application/octet-stream",
        Metadata: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self._check_op("create_multipart_upload", Bucket)
        uid = f"mp-{uuid.uuid4().hex[:12]}"
        self.multipart_uploads[uid] = {
            "Key": Key,
            "ContentType": ContentType,
            "Metadata": dict(Metadata or {}),
            "Parts": {},
        }
        return {"UploadId": uid}

    def upload_part(
        self,
        *,
        Bucket: str,
        Key: str,
        UploadId: str,
        PartNumber: int,
        Body: bytes,
    ) -> dict[str, Any]:
        self._check_op("upload_part", Bucket)
        mp = self.multipart_uploads.get(UploadId)
        if mp is None or mp["Key"] != Key:
            raise _FakeClientError("NoSuchUpload", 404, "Upload not found")
        etag = hashlib.md5(Body).hexdigest()
        mp["Parts"][PartNumber] = (bytes(Body), etag)
        return {"ETag": f'"{etag}"'}

    def complete_multipart_upload(
        self,
        *,
        Bucket: str,
        Key: str,
        UploadId: str,
        MultipartUpload: dict[str, Any],
    ) -> dict[str, Any]:
        self._check_op("complete_multipart_upload", Bucket)
        mp = self.multipart_uploads.pop(UploadId, None)
        if mp is None or mp["Key"] != Key:
            raise _FakeClientError("NoSuchUpload", 404, "Upload not found")
        assembled = bytearray()
        part_etags: list[bytes] = []
        for p in sorted(MultipartUpload["Parts"], key=lambda x: x["PartNumber"]):
            body, etag = mp["Parts"][p["PartNumber"]]
            assembled.extend(body)
            part_etags.append(bytes.fromhex(etag))
        # ETag multipart real en S3/R2: MD5(etags) + "-N", completamente distinto del SHA-256
        mp_etag = f"{hashlib.md5(b''.join(part_etags)).hexdigest()}-{len(part_etags)}"
        self.objects[Key] = {
            "Body": bytes(assembled),
            "ContentType": mp["ContentType"],
            "Metadata": mp["Metadata"],
            "ETag": f'"{mp_etag}"',
            "LastModified": dt.datetime.now(dt.timezone.utc),
        }
        return {"ETag": f'"{mp_etag}"'}

    def abort_multipart_upload(self, *, Bucket: str, Key: str, UploadId: str) -> dict[str, Any]:
        self._check_op("abort_multipart_upload", Bucket)
        self.multipart_uploads.pop(UploadId, None)
        self.aborted_uploads.append(UploadId)
        return {"ResponseMetadata": {"HTTPStatusCode": 204}}


def _make_test_config(*, key_prefix: str = "", threshold: int = 8192, part_size: int = 4096) -> R2Config:
    return R2Config(
        account_id="acct1234567890",
        access_key_id="TEST_ACCESS_KEY_ONLY",
        secret_access_key="TEST_SECRET_KEY_ONLY_NEVER_LOG",
        bucket="sonorad-test-bucket",
        region="auto",
        key_prefix=key_prefix,
        multipart_threshold_bytes=threshold,
        multipart_part_size_bytes=part_size,
        max_retries=2,
        base_backoff_sec=0.001,
        max_backoff_sec=0.005,
        allow_small_parts_for_test=True,
    )


# ---------------------------------------------------------------------------
# Suite 1: Pruebas unitarias (24 escenarios de Sección 10 + contrato/factory)
# ---------------------------------------------------------------------------

class Phase35DR2AdapterUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sonorad_35d_unit_")
        self.root = Path(self._tmp.name)
        self.fake_s3 = _FakeS3Client()
        self.cfg = _make_test_config()
        self.adapter = R2ObjectStorageAdapter(
            self.cfg,
            s3_client=self.fake_s3,
            sleep_fn=lambda _: None,
            jitter_fn=lambda _a, _b: 0.0,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_02_03_config_validation_redaction_and_factory_default_local(self) -> None:
        """Escenarios 1, 2, 3 y factory explícita (no activa R2 automáticamente)."""
        # 1. Configuración completa desde env dict
        env_ok = {
            "SONORA_R2_ACCOUNT_ID": "acct1234567890",
            "SONORA_R2_ACCESS_KEY_ID": "MY_TEST_AK",
            "SONORA_R2_SECRET_ACCESS_KEY": "MY_SUPER_SECRET_KEY",
            "SONORA_R2_BUCKET": "sonorad-test-bucket",
            "SONORA_R2_REGION": "auto",
        }
        cfg = R2Config.from_env(env_ok)
        self.assertEqual(cfg.endpoint_url, "https://acct1234567890.r2.cloudflarestorage.com")
        self.assertNotIn("MY_SUPER_SECRET_KEY", repr(cfg))
        self.assertNotIn("MY_TEST_AK", str(cfg))
        self.assertNotIn("MY_SUPER_SECRET_KEY", str(cfg.safe_summary()))

        # 2. Variables ausentes -> StorageConfigurationError explícito
        with self.assertRaises(StorageConfigurationError):
            R2Config.from_env({"SONORA_R2_BUCKET": "only-bucket"})

        # Endpoint HTTP inseguro rechazado
        with self.assertRaises(StorageConfigurationError):
            R2Config.from_env({**env_ok, "SONORA_R2_ENDPOINT_URL": "http://insecure.example.com"})

        # Parte multipart < 8 MiB rechazada fuera de modo test
        with self.assertRaises(StorageConfigurationError):
            R2Config(
                account_id="acct1234567890",
                access_key_id="AK",
                secret_access_key="SK",
                bucket="sonorad-test-bucket",
                multipart_part_size_bytes=1024,
            ).validated()

        # Factory: aun existiendo SONORA_R2_* en env, si SONORA_OBJECT_STORAGE_BACKEND no es "r2", usa local
        local_adapter = create_object_storage_adapter(local_root=self.root / "local_sim", env=env_ok)
        self.assertIsInstance(local_adapter, LocalSimulatedObjectStorage)

        # 3. Credenciales inválidas (401 / InvalidAccessKeyId) -> StorageAuthenticationError sin reintentos ni secreto
        self.fake_s3.inject_error(
            "get_object",
            _FakeClientError("InvalidAccessKeyId", 401, "Bad key TEST_SECRET_KEY_ONLY_NEVER_LOG"),
        )
        with self.assertRaises(StorageAuthenticationError) as ctx:
            self.adapter.get_bytes("a/b.bin")
        self.assertNotIn("TEST_SECRET_KEY_ONLY_NEVER_LOG", str(ctx.exception))
        self.assertEqual(self.adapter.metrics["retries"], 0)

    def test_04_05_06_put_get_bytes_json_and_streaming_file(self) -> None:
        """Escenarios 4, 5, 6, 13, 14, 22, 24: bytes, json, file streaming, SHA-256 real != ETag, metadata, cierre streams."""
        raw = b"SonorAD binary payload 3.5D" * 10
        expected_sha = hashlib.sha256(raw).hexdigest()
        meta = self.adapter.put_bytes("bin/item.bin", raw, content_type="application/octet-stream", metadata={"kind": "proxy"})
        self.assertEqual(meta.sha256, expected_sha)
        self.assertNotEqual(meta.etag, expected_sha)
        self.assertEqual(meta.metadata.get("sonora-sha256"), expected_sha)
        self.assertEqual(meta.metadata.get("kind"), "proxy")
        self.assertEqual(self.adapter.get_bytes("bin/item.bin"), raw)

        # JSON válido e inválido
        payload = {"video_id": "v1", "segments": [{"start_sec": 0.0, "end_sec": 1.0, "text": "Hola"}]}
        self.adapter.put_json("manifests/v1/manifest.json", payload)
        self.assertEqual(self.adapter.get_json("manifests/v1/manifest.json"), payload)

        self.adapter.put_bytes("manifests/v1/corrupt.json", b"{malformed json", content_type="application/json")
        with self.assertRaises(CorruptStoredObjectError):
            self.adapter.get_json("manifests/v1/corrupt.json")

        # Streaming file (single-part <= threshold) + verify_object_sha256_streaming + copy_to_file_streaming
        src_file = self.root / "small_proxy.mp4"
        file_bytes = b"\x00\x00\x00\x18ftypmp42" + (b"S" * 3000)
        src_file.write_bytes(file_bytes)
        fmeta = self.adapter.put_file("jobs/j1/proxy/small.mp4", src_file, content_type="video/mp4")
        self.assertEqual(fmeta.sha256, hashlib.sha256(file_bytes).hexdigest())
        self.assertTrue(self.adapter.verify_object_sha256_streaming("jobs/j1/proxy/small.mp4", fmeta.sha256))
        self.assertFalse(self.adapter.verify_object_sha256_streaming("jobs/j1/proxy/small.mp4", "0" * 64))

        dst_file = self.root / "downloaded_proxy.mp4"
        self.assertTrue(self.adapter.copy_to_file_streaming("jobs/j1/proxy/small.mp4", dst_file))
        self.assertEqual(dst_file.read_bytes(), file_bytes)
        # Cierre de recursos verificado
        self.assertGreaterEqual(len(self.fake_s3.closed_streams), 4)

    def test_07_08_09_10_11_12_head_exists_errors_and_bounded_retries(self) -> None:
        """Escenarios 7, 8, 9, 10, 11, 12: HEAD, exists, NoSuchKey, 403 vs 404, 429/5xx y reintentos limitados."""
        self.assertIsNone(self.adapter.head_object("missing/key.json"))
        self.assertFalse(self.adapter.object_exists("missing/key.json"))
        self.assertIsNone(self.adapter.get_bytes("missing/key.json"))

        self.adapter.put_bytes("docs/a.txt", b"hola", content_type="text/plain")
        h = self.adapter.head_object("docs/a.txt")
        assert h is not None
        self.assertEqual(h.size_bytes, 4)
        self.assertEqual(h.content_type, "text/plain")
        self.assertEqual(h.sha256, hashlib.sha256(b"hola").hexdigest())
        self.assertNotEqual(h.etag, h.sha256)
        self.assertTrue(self.adapter.object_exists("docs/a.txt"))

        # 403 AccessDenied NO se convierte en objeto inexistente y NO se reintenta
        self.fake_s3.inject_error("head_object", _FakeClientError("AccessDenied", 403, "Forbidden"))
        with self.assertRaises(StoragePermissionError):
            self.adapter.object_exists("docs/a.txt")
        self.assertEqual(self.adapter.metrics["retries"], 0)

        # 429 transitorio seguido de éxito -> reintenta y recupera
        self.fake_s3.inject_error("get_object", _FakeClientError("SlowDown", 429, "Rate limit"), times=2)
        self.assertEqual(self.adapter.get_bytes("docs/a.txt"), b"hola")
        self.assertEqual(self.adapter.metrics["retries"], 2)

        # 503 persistente más allá de max_retries -> falla con StorageTransientError (NO devuelve None)
        self.fake_s3.inject_error("get_object", _FakeClientError("ServiceUnavailable", 503, "Down"), times=5)
        with self.assertRaises(StorageTransientError):
            self.adapter.get_bytes("docs/a.txt")
        self.assertEqual(self.adapter.metrics["retries"], 4)  # +2 reintentos acotados

    def test_15_16_17_multipart_success_failure_abort_and_interruption(self) -> None:
        """Escenarios 15, 16, 17: multipart exitoso, fallo en parte con AbortMultipartUpload, cancelación."""
        big_file = self.root / "big_proxy.mp4"
        big_bytes = bytes((i % 251) for i in range(14_000))  # > 8192 threshold -> 4 partes de 4096/1712
        big_file.write_bytes(big_bytes)
        expected_sha = hashlib.sha256(big_bytes).hexdigest()

        # 15. Multipart exitoso con ETag distinto de SHA-256 y verificación posterior real
        meta = self.adapter.put_file("jobs/j_mp/proxy/big.mp4", big_file, content_type="video/mp4")
        self.assertEqual(meta.size_bytes, len(big_bytes))
        self.assertEqual(meta.sha256, expected_sha)
        self.assertIn("-4", meta.etag)
        self.assertNotEqual(meta.etag, expected_sha)
        self.assertEqual(self.adapter.metrics["multipart_uploads"], 1)
        self.assertEqual(self.adapter.get_bytes("jobs/j_mp/proxy/big.mp4"), big_bytes)

        # 16. Fallo permanente durante upload_part -> ejecuta AbortMultipartUpload y limpia carga abierta
        self.fake_s3.inject_error("upload_part", _FakeClientError("AccessDenied", 403, "Denied mid-upload"))
        with self.assertRaises(StoragePermissionError):
            self.adapter.put_file("jobs/j_mp/proxy/fail.mp4", big_file, content_type="video/mp4")
        self.assertEqual(len(self.fake_s3.aborted_uploads), 1)
        self.assertEqual(self.adapter.metrics["multipart_aborts"], 1)
        self.assertEqual(self.fake_s3.multipart_uploads, {})

        # 17. Cancelación en mitad de multipart -> AbortMultipartUpload + StorageUploadError
        calls = {"n": 0}

        def _cancel_on_second() -> bool:
            calls["n"] += 1
            return calls["n"] >= 4  # tras calcular SHA y enviar parte 1

        with self.assertRaises(StorageUploadError):
            self.adapter.put_file_streaming(
                "jobs/j_mp/proxy/cancel.mp4",
                big_file,
                content_type="video/mp4",
                cancel_check=_cancel_on_second,
            )
        self.assertEqual(len(self.fake_s3.aborted_uploads), 2)
        self.assertEqual(self.fake_s3.multipart_uploads, {})

    def test_18_19_20_21_23_pagination_idempotent_delete_prefix_sidecars_and_immutable_gen(self) -> None:
        """Escenarios 18, 19, 20, 21, 23: paginación, borrado idempotente, prefijos, sidecars, inmutabilidad."""
        prefixed_cfg = _make_test_config(key_prefix="sonorad-phase35d-tests/run-01")
        scoped = R2ObjectStorageAdapter(prefixed_cfg, s3_client=self.fake_s3, sleep_fn=lambda _: None)

        # Objeto fuera del prefijo (no debe ser visible ni borrable desde `scoped`)
        self.fake_s3.put_object(Bucket="sonorad-test-bucket", Key="prod/secret.json", Body=b"{}")

        # 18. Crear 8 objetos (> page_size=3 -> 3 páginas) + sidecar .meta.json y .part excluidos
        for i in range(8):
            scoped.put_json(f"items/item_{i:02d}.json", {"idx": i})
        self.fake_s3.put_object(
            Bucket="sonorad-test-bucket",
            Key="sonorad-phase35d-tests/run-01/items/.item_00.json.meta.json",
            Body=b"{}",
        )
        self.fake_s3.put_object(
            Bucket="sonorad-test-bucket",
            Key="sonorad-phase35d-tests/run-01/items/tmp.part",
            Body=b"x",
        )

        listed = scoped.list_keys("items/")
        self.assertEqual(len(listed), 8)
        self.assertEqual(listed[0], "items/item_00.json")
        self.assertEqual(listed[-1], "items/item_07.json")
        # 20. Objeto fuera de prefijo no aparece
        self.assertNotIn("prod/secret.json", scoped.list_keys(""))

        # 19. Eliminación idempotente vs 403
        self.assertTrue(scoped.delete_object("items/item_00.json"))
        self.assertTrue(scoped.delete_object("items/item_00.json"))  # idempotente
        self.assertFalse(scoped.object_exists("items/item_00.json"))
        self.assertIn("prod/secret.json", self.fake_s3.objects)  # intacto

        # 23. Protección contra sobrescritura de checkpoint inmutable por generación
        cp_key = "jobs/j99/blocks/b000_g1.json"
        scoped.put_json(cp_key, {"block": 0, "gen": 1, "text": "original"})
        # Reintento idéntico permitido
        scoped.put_json(cp_key, {"block": 0, "gen": 1, "text": "original"})
        # Sobrescritura con contenido distinto bloqueada
        with self.assertRaises(StorageIntegrityError):
            scoped.put_json(cp_key, {"block": 0, "gen": 1, "text": "alterado"})

    def test_contract_parity_between_local_and_r2_adapters(self) -> None:
        """Verifica paridad de contrato entre LocalSimulatedObjectStorage y R2ObjectStorageAdapter."""
        local_st: ObjectStorageAdapter = LocalSimulatedObjectStorage(self.root / "parity_local")
        r2_st: ObjectStorageAdapter = self.adapter

        for st in (local_st, r2_st):
            m1 = st.put_bytes("parity/a.bin", b"123456", content_type="application/octet-stream")
            self.assertEqual(m1.size_bytes, 6)
            self.assertTrue(st.object_exists("parity/a.bin"))
            self.assertEqual(st.get_bytes("parity/a.bin"), b"123456")
            h = st.head_object("parity/a.bin")
            assert h is not None
            self.assertEqual(h.size_bytes, 6)
            self.assertEqual(st.list_keys("parity/"), ["parity/a.bin"])
            self.assertTrue(st.delete_object("parity/a.bin"))
            self.assertFalse(st.object_exists("parity/a.bin"))


# ---------------------------------------------------------------------------
# Suite 2: Integración aislada con arquitectura SonorAD (12 requisitos de Sección 12)
# ---------------------------------------------------------------------------

class Phase35DR2SonoradArchitectureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sonorad_35d_arch_")
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "coord.sqlite3"
        self.fake_s3 = _FakeS3Client()
        self.cfg = _make_test_config(key_prefix="sonorad-arch-test")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _build_stack(self):
        storage = R2ObjectStorageAdapter(self.cfg, s3_client=self.fake_s3, sleep_fn=lambda _: None)
        job_store = DurableJobStore(storage)
        leases = SqliteLeaseCoordinator(self.db_path, default_ttl_sec=120.0)
        repo = LocalStateRepository(job_store, leases, db_path_provider=self.db_path)
        cm = GeminiCheckpointManager(storage, job_store, state_repository=repo, lease_coordinator=leases)
        return storage, job_store, leases, repo, cm

    def test_12_sonorad_architecture_scenarios_with_r2_adapter(self) -> None:
        """Valida los 12 requisitos de integración R2 + StateRepository + LeaseCoordinator + Fencing."""
        storage, job_store, leases, repo, cm = self._build_stack()
        proxy_bytes = b"\x00\x00\x00\x18ftypmp42" + (b"P" * 2048)
        psha = hashlib.sha256(proxy_bytes).hexdigest()
        params_fp = "m=both|ext=0|fps=1|gen=1"

        repo.create_job(job_id="job_r2_01", work_id="w_r2_01", owner_id="cli_r2", proxy_sha256=psha)
        job_store.save_proxy("job_r2_01", proxy_bytes)
        repo.update_job_state("job_r2_01", DurableJobState.QUEUED)

        # 1 y 2. Adquirir token 1, guardar checkpoint por generación y registrar referencia autoritativa
        acq1 = repo.acquire_job_lease("job_r2_01", "worker-1", ttl_sec=60.0, now_ts=1000.0)
        assert acq1.acquired and acq1.lease is not None
        self.assertEqual(acq1.lease.fencing_token, 1)
        repo.update_job_state(
            "job_r2_01",
            DurableJobState.ANALYZING,
            fencing_token=1,
            worker_id="worker-1",
            lease_id=acq1.lease.lease_id,
            now_ts=1001.0,
        )
        job = repo.get_job("job_r2_01")
        assert job is not None
        spec0 = BlockSpec(block_index=0, start_sec=0.0, end_sec=240.0)
        cp1 = cm.commit_block_result(
            job=job,
            spec=spec0,
            model_used="gemini-sim",
            result_json={"segments": [{"type": "ad", "start_sec": 1.0, "end_sec": 2.0, "text": "gen1"}], "summary": "g1"},
            params_fingerprint=params_fp,
            worker_id="worker-1",
            require_job_lease=True,
            lease_id=acq1.lease.lease_id,
            fencing_token=1,
            now_ts=1002.0,
        )
        key_g1 = cm.block_object_key("job_r2_01", cp1.block_id, fencing_token=1)
        self.assertTrue(storage.object_exists(key_g1))

        # 3 y 4. Recuperarlo desde R2 y validar SHA-256 real
        refs = repo.list_checkpoint_references("job_r2_01")
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0].object_key, key_g1)
        self.assertTrue(storage.verify_object_sha256_streaming(key_g1, refs[0].sha256))

        # 5 y 6. Reconstruir el repositorio desde cero y verificar que el checkpoint sigue reconocido
        storage2, _, _, repo2, cm2 = self._build_stack()
        loaded = cm2.load_valid_completed_blocks("job_r2_01", psha, params_fp)
        self.assertIn(0, loaded)
        self.assertEqual(loaded[0].fencing_token, 1)

        # 7 y 8. Crear un objeto físico huérfano en R2 sin referencia autoritativa -> NO se acepta
        orphan_key = cm2.block_object_key("job_r2_01", "orphan_b1", fencing_token=1)
        storage2.put_json(
            orphan_key,
            {
                "block_id": "orphan_b1",
                "job_id": "job_r2_01",
                "work_id": "w_r2_01",
                "proxy_sha256": psha,
                "params_fingerprint": params_fp,
                "block_index": 1,
                "start_sec": 240.0,
                "end_sec": 480.0,
                "model_used": "gemini-sim",
                "validation_status": "VALID",
                "result_json": {"segments": [{"type": "ad", "start_sec": 241.0, "end_sec": 242.0, "text": "huerfano"}]},
                "fencing_token": 1,
            },
        )
        loaded_after_orphan = cm2.load_valid_completed_blocks("job_r2_01", psha, params_fp)
        self.assertNotIn(1, loaded_after_orphan)

        # 9 y 10. Simular pérdida de lease (expira worker-1, adquiere worker-2 con token 2); worker-1 rechazado
        acq2 = repo2.acquire_job_lease("job_r2_01", "worker-2", ttl_sec=120.0, now_ts=1200.0)
        assert acq2.acquired and acq2.lease is not None
        self.assertEqual(acq2.lease.fencing_token, 2)
        spec1 = BlockSpec(block_index=1, start_sec=240.0, end_sec=480.0)
        job2 = repo2.get_job("job_r2_01")
        assert job2 is not None
        with self.assertRaises(FencingTokenMismatchError):
            cm2.commit_block_result(
                job=job2,
                spec=spec1,
                model_used="gemini-sim",
                result_json={"segments": [{"type": "ad", "start_sec": 241.0, "end_sec": 242.0, "text": "stale"}], "summary": "s"},
                params_fingerprint=params_fp,
                worker_id="worker-1",
                require_job_lease=True,
                lease_id=acq1.lease.lease_id,
                fencing_token=1,
                now_ts=1205.0,
            )

        # 11 y 12. Nuevo fencing_token=2 registra su propia generación (_g2.json) sin sobrescribir _g1.json
        cp2 = cm2.commit_block_result(
            job=job2,
            spec=spec1,
            model_used="gemini-sim",
            result_json={"segments": [{"type": "ad", "start_sec": 241.0, "end_sec": 242.0, "text": "gen2"}], "summary": "g2"},
            params_fingerprint=params_fp,
            worker_id="worker-2",
            require_job_lease=True,
            lease_id=acq2.lease.lease_id,
            fencing_token=2,
            now_ts=1206.0,
        )
        key_g2 = cm2.block_object_key("job_r2_01", cp2.block_id, fencing_token=2)
        self.assertTrue(storage2.object_exists(key_g1))
        self.assertTrue(storage2.object_exists(key_g2))
        self.assertNotEqual(key_g1, key_g2)
        final_valid = cm2.load_valid_completed_blocks("job_r2_01", psha, params_fp)
        self.assertEqual(sorted(final_valid.keys()), [0, 1])
        self.assertEqual(final_valid[0].fencing_token, 1)
        self.assertEqual(final_valid[1].fencing_token, 2)


# ---------------------------------------------------------------------------
# Suite 3: Integración REAL con Cloudflare R2 (SOLO con credenciales explícitas de pruebas)
# ---------------------------------------------------------------------------

def _real_r2_tests_enabled() -> bool:
    if (os.getenv("SONORA_R2_RUN_REAL_TESTS") or "").strip() != "1":
        return False
    required = ("SONORA_R2_ACCESS_KEY_ID", "SONORA_R2_SECRET_ACCESS_KEY", "SONORA_R2_BUCKET")
    has_ep = bool((os.getenv("SONORA_R2_ENDPOINT_URL") or "").strip() or (os.getenv("SONORA_R2_ACCOUNT_ID") or "").strip())
    return has_ep and all(bool((os.getenv(k) or "").strip()) for k in required)


@unittest.skipUnless(
    _real_r2_tests_enabled(),
    "Credenciales de bucket de pruebas R2 no configuradas (SONORA_R2_* + SONORA_R2_RUN_REAL_TESTS=1).",
)
class Phase35DR2RealIntegrationTests(unittest.TestCase):
    """Escenarios A-L contra un bucket real de pruebas usando prefijo exclusivo sonorad-phase35d-tests/{execution_id}/."""

    def test_real_r2_end_to_end_isolated_prefix(self) -> None:
        exec_id = uuid.uuid4().hex[:12]
        prefix = f"sonorad-phase35d-tests/{exec_id}"
        cfg = R2Config.from_env(key_prefix=prefix)
        adapter = R2ObjectStorageAdapter(cfg)
        created_keys: list[str] = []

        with tempfile.TemporaryDirectory(prefix="sonorad_35d_real_") as tmpdir:
            tmp = Path(tmpdir)
            try:
                # A. Binario
                bdata = b"SonorAD-R2-real-test-binary-" + os.urandom(2048)
                adapter.put_bytes("a/bin.dat", bdata, content_type="application/octet-stream", metadata={"phase": "3.5d"})
                created_keys.append("a/bin.dat")
                self.assertEqual(adapter.get_bytes("a/bin.dat"), bdata)

                # B. JSON
                jdata = {"exec_id": exec_id, "ok": True}
                adapter.put_json("b/data.json", jdata)
                created_keys.append("b/data.json")
                self.assertEqual(adapter.get_json("b/data.json"), jdata)

                # C y D. Archivo streaming + SHA-256
                fsmall = tmp / "stream.bin"
                fsmall.write_bytes(os.urandom(65536))
                fmeta = adapter.put_file("c/stream.bin", fsmall)
                created_keys.append("c/stream.bin")
                self.assertTrue(adapter.verify_object_sha256_streaming("c/stream.bin", fmeta.sha256))

                # E, F y J. HEAD, inexistente y metadata
                head = adapter.head_object("a/bin.dat")
                assert head is not None
                self.assertEqual(head.metadata.get("phase"), "3.5d")
                self.assertFalse(adapter.object_exists("missing/nope.bin"))

                # G. Listado
                listed = adapter.list_keys("")
                self.assertGreaterEqual(len(listed), 3)

                # H. Multipart (>= 17 MiB)
                fbig = tmp / "multipart_17m.bin"
                fbig.write_bytes(os.urandom(17 * 1024 * 1024))
                mp_meta = adapter.put_file("h/multipart_17m.bin", fbig)
                created_keys.append("h/multipart_17m.bin")
                self.assertEqual(mp_meta.size_bytes, 17 * 1024 * 1024)
            finally:
                # K y L. Limpieza total del prefijo temporal
                for k in list(set(created_keys + adapter.list_keys(""))):
                    adapter.delete_object(k)
                self.assertEqual(adapter.list_keys(""), [])


if __name__ == "__main__":
    unittest.main()
