"""Pruebas aisladas de persistencia del catálogo comunitario (Fase 15A) sin tocar R2 de producción."""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from fastapi.testclient import TestClient

from src import catalog_store, cloud_cache, state_store
import server


class _FakeR2Client:
    """Emulador en memoria de boto3 S3/R2 completamente aislado de producción."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.get_calls: int = 0
        self.put_calls: int = 0
        self.list_calls: int = 0
        self.fail_reads: bool = False
        self.fail_lists: bool = False
        self.fail_uploads: bool = False
        self.fail_puts: bool = False
        self.page_cap: int = 1000
        self._lock = threading.Lock()

    def upload_file(self, filename: str, bucket: str, key: str, ExtraArgs: dict | None = None) -> None:
        with self._lock:
            self.put_calls += 1
            if self.fail_uploads:
                raise ConnectionError("Simulated R2 upload outage")
            self.objects[key] = Path(filename).read_bytes()

    def download_file(self, bucket: str, key: str, filename: str) -> None:
        with self._lock:
            self.get_calls += 1
            if self.fail_reads:
                raise ConnectionError("Simulated R2 read outage")
            if key not in self.objects:
                raise KeyError("NoSuchKey")
            Path(filename).write_bytes(self.objects[key])

    def put_object(self, Bucket: str, Key: str, Body: bytes, ContentType: str = "application/json") -> None:
        with self._lock:
            self.put_calls += 1
            if self.fail_puts:
                raise ConnectionError("Simulated R2 put outage")
            self.objects[Key] = bytes(Body)

    def get_object(self, Bucket: str, Key: str) -> dict:
        with self._lock:
            self.get_calls += 1
            if self.fail_reads:
                raise ConnectionError("Simulated R2 read outage")
            if Key not in self.objects:
                raise KeyError("NoSuchKey")
            return {"Body": io.BytesIO(self.objects[Key])}

    def list_objects_v2(self, Bucket: str, Prefix: str = "", MaxKeys: int = 1000, ContinuationToken: str | None = None) -> dict:
        with self._lock:
            self.list_calls += 1
            if self.fail_reads or self.fail_lists:
                raise ConnectionError("Simulated R2 list outage")
            all_matching = sorted(k for k in self.objects if k.startswith(Prefix))
            start = int(ContinuationToken) if ContinuationToken is not None else 0
            step = min(MaxKeys, self.page_cap)
            page = all_matching[start : start + step]
            next_idx = start + len(page)
            truncated = next_idx < len(all_matching)
            resp: dict = {"Contents": [{"Key": k} for k in page], "IsTruncated": truncated}
            if truncated:
                resp["NextContinuationToken"] = str(next_idx)
            return resp


def _sample_manifest(video_id: str, title: str, source_type: str = "youtube", mode: str = "ad") -> dict:
    return {
        "schema_version": 1,
        "source_type": source_type,
        "source_url": f"https://www.youtube.com/watch?v={video_id}" if source_type == "youtube" else None,
        "video_id": video_id,
        "title": title,
        "summary": f"Resumen accesible de {title}.",
        "duration_sec": 263.0,
        "language": "es-MX",
        "mode": mode,
        "default_track": "tts_ad",
        "tracks": {},
        "ducking_regions": [],
        "ducking_by_track": {"tts_ad": [], "tts_dub": [], "tts_dub_ad": []},
        "segments": [
            {
                "type": "ad",
                "start_sec": 1.0,
                "end_sec": 5.0,
                "character_name": "Narrador",
                "voice_profile": "narrator_ad",
                "emotion": "neutral",
                "is_thought": False,
                "text": "Escena inicial de prueba.",
            }
        ],
        "created_at": "2026-12-30T17:00:00+00:00",
    }


class CatalogPersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="sonora_catalog_test_"))
        self._orig_cache = server.CACHE_ROOT
        self._orig_jobs_root = server.JOBS_WORK_ROOT
        self._orig_db = os.environ.get("SONORA_STATE_DB")
        server.CACHE_ROOT = self._tmp / "cache"
        server.JOBS_WORK_ROOT = self._tmp / "jobs"
        server.CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        server.JOBS_WORK_ROOT.mkdir(parents=True, exist_ok=True)
        os.environ["SONORA_STATE_DB"] = str(self._tmp / "state.db")
        state_store._INITIALIZED_DBS.clear()
        catalog_store.reset_catalog_memory_state()
        with server._RATE_LOCK:
            server._RATE_BUCKETS.clear()
        self.fake_r2 = _FakeR2Client()
        self._r2_patch = mock.patch.object(cloud_cache, "_get_r2_client", return_value=(self.fake_r2, "test-bucket"))
        self._r2_patch.start()
        self.client = TestClient(server.app)

    def tearDown(self) -> None:
        self._r2_patch.stop()
        server.CACHE_ROOT = self._orig_cache
        server.JOBS_WORK_ROOT = self._orig_jobs_root
        if self._orig_db is None:
            os.environ.pop("SONORA_STATE_DB", None)
        else:
            os.environ["SONORA_STATE_DB"] = self._orig_db
        state_store._INITIALIZED_DBS.clear()
        catalog_store.reset_catalog_memory_state()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _write_pkg(self, video_id: str, manifest: dict) -> Path:
        pkg_dir = server.CACHE_ROOT / video_id
        pkg_dir.mkdir(parents=True, exist_ok=True)
        mp = pkg_dir / "manifest.json"
        mp.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        return mp

    # 1 y 4. GET /catalog recupera entradas persistidas tras reinicio simulado con CACHE_ROOT vacío
    def test_01_and_04_catalog_recovers_after_simulated_restart_with_empty_cache_root(self) -> None:
        mp = self._write_pkg("UXqq0ZvbOnk", _sample_manifest("UXqq0ZvbOnk", "CHARGE - Blender"))
        ok = catalog_store.publish_youtube_catalog_entry("UXqq0ZvbOnk", mp, mp.parent)
        self.assertTrue(ok)

        # Simular reinicio completo de Render: borrar CACHE_ROOT, borrar SQLite efímero y reiniciar memoria
        shutil.rmtree(server.CACHE_ROOT)
        server.CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        os.environ["SONORA_STATE_DB"] = str(self._tmp / "state_after_restart.db")
        state_store._INITIALIZED_DBS.clear()
        catalog_store.reset_catalog_memory_state()

        gets_before = self.fake_r2.get_calls
        resp = self.client.get("/catalog")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["items"][0]["video_id"], "UXqq0ZvbOnk")
        self.assertEqual(data["items"][0]["title"], "CHARGE - Blender")
        # Solo 1 lectura R2 (index.json) en arranque en frío y 0 en la segunda consulta (TTL caché)
        self.assertEqual(self.fake_r2.get_calls - gets_before, 1)
        resp2 = self.client.get("/catalog")
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(self.fake_r2.get_calls - gets_before, 1)

    # 2. Paquete existente en disco y R2 no aparece duplicado
    def test_02_no_duplicates_when_present_in_disk_and_r2(self) -> None:
        mp = self._write_pkg("r6sGWTCMz2k", _sample_manifest("r6sGWTCMz2k", "Fourier Series"))
        self.assertTrue(catalog_store.publish_youtube_catalog_entry("r6sGWTCMz2k", mp, mp.parent))

        resp = self.client.get("/catalog")
        self.assertEqual(resp.status_code, 200)
        ids = [i["video_id"] for i in resp.json()["items"]]
        self.assertEqual(ids, ["r6sGWTCMz2k"])

    # 3. Paquetes privados local_* nunca aparecen en el catálogo público
    def test_03_private_local_packages_excluded_from_public_catalog(self) -> None:
        mp_local = self._write_pkg("local_priv_1234567890ab", _sample_manifest("local_priv_1234567890ab", "Privado", source_type="local"))
        self.assertFalse(catalog_store.publish_youtube_catalog_entry("local_priv_1234567890ab", mp_local, mp_local.parent))

        mp_pub = self._write_pkg("UXqq0ZvbOnk", _sample_manifest("UXqq0ZvbOnk", "Público"))
        self.assertTrue(catalog_store.publish_youtube_catalog_entry("UXqq0ZvbOnk", mp_pub, mp_pub.parent))

        resp = self.client.get("/catalog")
        ids = [i["video_id"] for i in resp.json()["items"]]
        self.assertEqual(ids, ["UXqq0ZvbOnk"])

    # 5. Índice ausente se recupera desde items/ y manifiestos heredados youtube/ sin destruir paquetes
    def test_05_missing_index_recovers_from_items_and_legacy_manifests_non_destructively(self) -> None:
        # Insertar un manifest heredado directamente en R2 sin index.json ni items/
        legacy_m = _sample_manifest("S4av2CfdM3k", "Ray Gunn Legacy")
        self.fake_r2.objects["youtube/S4av2CfdM3k/manifest.json"] = json.dumps(legacy_m).encode("utf-8")

        resp = self.client.get("/catalog")
        self.assertEqual(resp.status_code, 200)
        ids = [i["video_id"] for i in resp.json()["items"]]
        self.assertIn("S4av2CfdM3k", ids)
        # El objeto heredado original sigue intacto y se reconstruyó community/catalog/index.json
        self.assertIn("youtube/S4av2CfdM3k/manifest.json", self.fake_r2.objects)
        self.assertIn(catalog_store.R2_CATALOG_INDEX_KEY, self.fake_r2.objects)

    # 6. Fallo temporal de R2 no elimina entradas locales persistidas
    def test_06_temporary_r2_outage_does_not_delete_entries(self) -> None:
        mp = self._write_pkg("UXqq0ZvbOnk", _sample_manifest("UXqq0ZvbOnk", "CHARGE"))
        self.assertTrue(catalog_store.publish_youtube_catalog_entry("UXqq0ZvbOnk", mp, mp.parent))

        # Borrar disco CACHE_ROOT, expirar TTL y simular caída temporal de R2
        shutil.rmtree(server.CACHE_ROOT)
        server.CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        catalog_store.reset_catalog_memory_state()
        self.fake_r2.fail_reads = True

        resp = self.client.get("/catalog")
        self.assertEqual(resp.status_code, 200)
        ids = [i["video_id"] for i in resp.json()["items"]]
        self.assertEqual(ids, ["UXqq0ZvbOnk"])

    # 7 y 8. Escritura interrumpida no publica paquete incompleto y conserva la versión anterior válida
    def test_07_and_08_interrupted_write_preserves_previous_valid_version(self) -> None:
        mp_v1 = self._write_pkg("UXqq0ZvbOnk", _sample_manifest("UXqq0ZvbOnk", "Versión 1 Válida"))
        self.assertTrue(catalog_store.publish_youtube_catalog_entry("UXqq0ZvbOnk", mp_v1, mp_v1.parent))

        # Intentar publicar v2 cuando falla la subida de manifest.json a R2
        mp_v2 = self._write_pkg("UXqq0ZvbOnk", _sample_manifest("UXqq0ZvbOnk", "Versión 2 Interrumpida"))
        self.fake_r2.fail_uploads = True
        self.assertFalse(catalog_store.publish_youtube_catalog_entry("UXqq0ZvbOnk", mp_v2, mp_v2.parent))
        self.fake_r2.fail_uploads = False

        # El índice en R2 debe seguir apuntando a Versión 1 Válida
        r2_idx = json.loads(self.fake_r2.objects[catalog_store.R2_CATALOG_INDEX_KEY].decode("utf-8"))
        self.assertEqual(r2_idx["items"][0]["title"], "Versión 1 Válida")

        # Un manifest corrupto/vacío tampoco se publica
        bad_mp = self._write_pkg("BAD00000001", {"video_id": "BAD00000001", "source_type": "youtube", "segments": [], "tracks": {}})
        self.assertFalse(catalog_store.publish_youtube_catalog_entry("BAD00000001", bad_mp, bad_mp.parent))

    # 9, 10, 11 y 12. Compatibilidad tracks, descarga de archivos, autorización local_* y contrato JSON Android
    def test_09_to_12_tracks_download_private_auth_and_android_contract(self) -> None:
        mp = self._write_pkg("UXqq0ZvbOnk", _sample_manifest("UXqq0ZvbOnk", "CHARGE - Contract"))
        self.assertTrue(catalog_store.publish_youtube_catalog_entry("UXqq0ZvbOnk", mp, mp.parent))

        # 12. Contrato JSON exacto esperado por CatalogResponse / CatalogItem en Android
        cat = self.client.get("/catalog").json()
        self.assertIn("count", cat)
        self.assertIn("items", cat)
        item = cat["items"][0]
        for key in ("video_id", "title", "summary", "source_type", "duration_sec", "mode", "tracks", "total_size_bytes"):
            self.assertIn(key, item)

        # 9 y 10. GET /tracks/youtube/{video_id} y descarga de manifest.json (incluso tras vaciar CACHE_ROOT)
        shutil.rmtree(server.CACHE_ROOT)
        server.CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        tr = self.client.get("/tracks/youtube/UXqq0ZvbOnk")
        self.assertEqual(tr.status_code, 200)
        m_url = tr.json()["manifest_url"]
        dl = self.client.get(m_url)
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl.json()["video_id"], "UXqq0ZvbOnk")

        # 11. Autorización de paquetes privados local_* intacta (sin auth -> 401; otro usuario -> 403)
        reg_a = self.client.post("/auth/register").json()
        reg_b = self.client.post("/auth/register").json()
        state_store.register_package_owner("local_secret_1234567890ab", reg_a["client_id"], "local")
        self._write_pkg("local_secret_1234567890ab", _sample_manifest("local_secret_1234567890ab", "Privado A", source_type="local"))

        self.assertEqual(self.client.get("/tracks/youtube/local_secret_1234567890ab").status_code, 401)
        self.assertEqual(
            self.client.get(
                "/tracks/youtube/local_secret_1234567890ab",
                headers={"X-Client-Id": reg_b["client_id"], "Authorization": f"Bearer {reg_b['client_secret']}"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(
                "/tracks/youtube/local_secret_1234567890ab",
                headers={"X-Client-Id": reg_a["client_id"], "Authorization": f"Bearer {reg_a['client_secret']}"},
            ).status_code,
            200,
        )

    # Concurrencia: múltiples publicaciones simultáneas sin pérdida de entradas
    def test_13_concurrent_publications_preserve_all_entries(self) -> None:
        errors: list[Exception] = []

        def _pub(idx: int) -> None:
            try:
                vid = f"VIDCONC00{idx:02d}"
                mp = self._write_pkg(vid, _sample_manifest(vid, f"Video Concurrente {idx}"))
                ok = catalog_store.publish_youtube_catalog_entry(vid, mp, mp.parent)
                if not ok:
                    raise AssertionError(f"Falló publicación {vid}")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_pub, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        t0 = time.perf_counter()
        resp = self.client.get("/catalog")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["count"], 6)
        self.assertLess(elapsed_ms, 500.0)

    # A & B. Reinicio simulado de Render + publicación ANTES de GET /catalog conserva todas las entradas previas
    def test_14_restart_and_publish_before_get_catalog_preserves_all_prior_entries(self) -> None:
        mp1 = self._write_pkg("VIDPREV0001", _sample_manifest("VIDPREV0001", "Video Previo 1"))
        mp2 = self._write_pkg("VIDPREV0002", _sample_manifest("VIDPREV0002", "Video Previo 2"))
        self.assertTrue(catalog_store.publish_youtube_catalog_entry("VIDPREV0001", mp1, mp1.parent))
        self.assertTrue(catalog_store.publish_youtube_catalog_entry("VIDPREV0002", mp2, mp2.parent))

        # Simular reinicio completo de Render (CACHE_ROOT y SQLite vacíos)
        shutil.rmtree(server.CACHE_ROOT)
        server.CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        os.environ["SONORA_STATE_DB"] = str(self._tmp / "state_restart_pre_get.db")
        state_store._INITIALIZED_DBS.clear()
        catalog_store.reset_catalog_memory_state()

        # Publicar un nuevo video ANTES de cualquier GET /catalog
        mp3 = self._write_pkg("VIDNEW00003", _sample_manifest("VIDNEW00003", "Video Nuevo 3"))
        self.assertTrue(catalog_store.publish_youtube_catalog_entry("VIDNEW00003", mp3, mp3.parent))

        # Confirmar que las 3 entradas están tanto en GET /catalog como en R2 index.json
        resp = self.client.get("/catalog")
        self.assertEqual(resp.status_code, 200)
        ids = {i["video_id"] for i in resp.json()["items"]}
        self.assertEqual(ids, {"VIDPREV0001", "VIDPREV0002", "VIDNEW00003"})

        r2_idx = json.loads(self.fake_r2.objects[catalog_store.R2_CATALOG_INDEX_KEY].decode("utf-8"))
        self.assertEqual({i["video_id"] for i in r2_idx["items"]}, {"VIDPREV0001", "VIDPREV0002", "VIDNEW00003"})

        # Si tras reinicio falla la lectura de R2 al publicar, NO debe sobrescribir index.json
        shutil.rmtree(server.CACHE_ROOT)
        server.CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        os.environ["SONORA_STATE_DB"] = str(self._tmp / "state_restart_r2_fail.db")
        state_store._INITIALIZED_DBS.clear()
        catalog_store.reset_catalog_memory_state()
        self.fake_r2.fail_reads = True
        mp4 = self._write_pkg("VIDNEW00004", _sample_manifest("VIDNEW00004", "Video Nuevo 4"))
        self.assertTrue(catalog_store.publish_youtube_catalog_entry("VIDNEW00004", mp4, mp4.parent))
        self.fake_r2.fail_reads = False
        # index.json aún conserva los 3 previos (no fue truncado a 1) y el 4º quedó en items/
        r2_idx_after = json.loads(self.fake_r2.objects[catalog_store.R2_CATALOG_INDEX_KEY].decode("utf-8"))
        self.assertEqual({i["video_id"] for i in r2_idx_after["items"]}, {"VIDPREV0001", "VIDPREV0002", "VIDNEW00003"})
        self.assertIn(f"{catalog_store.R2_CATALOG_ITEMS_PREFIX}VIDNEW00004.json", self.fake_r2.objects)

    # C, D y E. Fallo de R2 durante primera recuperación NO bloquea _R2_RECOVERED_ONCE; recupera al volver R2
    def test_15_recovery_failure_does_not_lock_flag_and_recovers_after_r2_returns(self) -> None:
        item = catalog_store.build_catalog_entry_from_manifest(_sample_manifest("VIDREC00001", "Recuperable 1"), 4000)
        self.fake_r2.objects[f"{catalog_store.R2_CATALOG_ITEMS_PREFIX}VIDREC00001.json"] = json.dumps(item).encode("utf-8")
        # Sin index.json y con fallo en list_objects_v2 durante el primer intento
        self.fake_r2.fail_lists = True
        r1 = self.client.get("/catalog")
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()["count"], 0)
        self.assertFalse(catalog_store._R2_RECOVERED_ONCE)

        # Al restablecerse R2, el siguiente GET /catalog recupera completamente y activa _R2_RECOVERED_ONCE
        self.fake_r2.fail_lists = False
        r2 = self.client.get("/catalog")
        self.assertEqual(r2.status_code, 200)
        self.assertEqual([i["video_id"] for i in r2.json()["items"]], ["VIDREC00001"])
        self.assertTrue(catalog_store._R2_RECOVERED_ONCE)

    # F, G y H. JSON corrupto en index.json reconstruye desde items/ y maneja caída simultánea de R2
    def test_16_corrupt_index_json_rebuilds_from_items_and_handles_outage_safely(self) -> None:
        item = catalog_store.build_catalog_entry_from_manifest(_sample_manifest("VIDCORR0001", "Desde Item"), 3200)
        item_key = f"{catalog_store.R2_CATALOG_ITEMS_PREFIX}VIDCORR0001.json"
        self.fake_r2.objects[item_key] = json.dumps(item).encode("utf-8")
        self.fake_r2.objects[catalog_store.R2_CATALOG_INDEX_KEY] = b"{corrupt_json_truncated"

        # Caso H: índice corrupto + R2 list inaccesible simultáneamente -> conserva SQLite local sin crashear
        state_store.upsert_catalog_entry(
            catalog_store.build_catalog_entry_from_manifest(_sample_manifest("VIDLOCALSQL", "Previo SQLite"), 1500)
        )
        self.fake_r2.fail_lists = True
        r_outage = self.client.get("/catalog")
        self.assertEqual(r_outage.status_code, 200)
        self.assertIn("VIDLOCALSQL", [i["video_id"] for i in r_outage.json()["items"]])
        self.assertFalse(catalog_store._R2_RECOVERED_ONCE)

        # Caso F y G: al restablecerse R2, reconstruye index.json desde items/ sin borrar objetos originales
        self.fake_r2.fail_lists = False
        r_fixed = self.client.get("/catalog")
        self.assertEqual(r_fixed.status_code, 200)
        self.assertIn("VIDCORR0001", [i["video_id"] for i in r_fixed.json()["items"]])
        self.assertIn(item_key, self.fake_r2.objects)
        rebuilt = json.loads(self.fake_r2.objects[catalog_store.R2_CATALOG_INDEX_KEY].decode("utf-8"))
        self.assertIn("VIDCORR0001", {i["video_id"] for i in rebuilt["items"]})

    # I y J. Recuperación paginada de >1,000 objetos (1,250 entradas en varias páginas sin pérdida)
    def test_17_paginated_recovery_over_1000_objects_across_multiple_pages(self) -> None:
        total_items = 1250
        self.fake_r2.page_cap = 300  # fuerza 5 páginas en list_objects_v2
        for idx in range(total_items):
            vid = f"VIDPG{idx:06d}"
            entry = {
                "video_id": vid,
                "namespace": "youtube",
                "title": f"Video Paginado {idx}",
                "summary": "Resumen breve.",
                "source_type": "youtube",
                "duration_sec": 120.0,
                "mode": "ad",
                "tracks": [],
                "total_size_bytes": 2048,
                "created_at": "2026-12-30T17:00:00+00:00",
                "updated_at": 1700000000.0 + idx,
            }
            self.fake_r2.objects[f"{catalog_store.R2_CATALOG_ITEMS_PREFIX}{vid}.json"] = json.dumps(entry).encode("utf-8")

        # Sin index.json: debe recorrer las 5 páginas y recuperar los 1,250 registros en SQLite
        recovered_count, complete = catalog_store._recover_catalog_from_r2_objects_locked()
        self.assertTrue(complete)
        self.assertEqual(recovered_count, total_items)
        self.assertGreaterEqual(self.fake_r2.list_calls, 5)
        all_sqlite = state_store.list_catalog_entries()
        self.assertEqual(len(all_sqlite), total_items)
        # GET /catalog sigue paginando de forma segura y compatible con Android
        r_page1 = self.client.get("/catalog?limit=50&offset=0")
        self.assertEqual(r_page1.status_code, 200)
        self.assertEqual(r_page1.json()["count"], 50)
        r_page2 = self.client.get("/catalog?limit=50&offset=50")
        self.assertEqual(r_page2.status_code, 200)
        self.assertEqual(r_page2.json()["count"], 50)
        ids_p1 = {i["video_id"] for i in r_page1.json()["items"]}
        ids_p2 = {i["video_id"] for i in r_page2.json()["items"]}
        self.assertTrue(ids_p1.isdisjoint(ids_p2))


if __name__ == "__main__":
    unittest.main(verbosity=2)
