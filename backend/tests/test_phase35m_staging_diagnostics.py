"""Unit tests for Fase 3.5M staging diagnostics, .dockerignore, and workflow triggers."""

from __future__ import annotations

import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = BACKEND_ROOT.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from src.mem_diag import get_memory_snapshot, log_memory_snapshot


class TestPhase35MStagingDiagnostics(unittest.TestCase):
    def test_01_mem_diag_snapshot_is_safe_and_non_sensitive(self) -> None:
        snap = get_memory_snapshot()
        self.assertIsInstance(snap, dict)
        self.assertIn("pid", snap)
        self.assertIn("py_threads", snap)
        self.assertGreaterEqual(snap["py_threads"], 1)

        buf = io.StringIO()
        with redirect_stdout(buf):
            logged = log_memory_snapshot("unit_test_stage", job_id="job_35m_test", extra={"route": "reused_proxy"})
        line = buf.getvalue().strip()
        self.assertTrue(line.startswith("[MEM_DIAG] stage=unit_test_stage"))
        self.assertIn("job_id=job_35m_test", line)
        self.assertIn("route=reused_proxy", line)
        self.assertEqual(logged["pid"], snap["pid"])
        for forbidden in ("GEMINI_API_KEY", "SECRET", "PASSWORD", "postgresql://"):
            self.assertNotIn(forbidden, line)

    def test_02_dockerignore_excludes_secrets_venvs_dbs_and_media(self) -> None:
        di_path = BACKEND_ROOT / ".dockerignore"
        self.assertTrue(di_path.is_file())
        content = di_path.read_text(encoding="utf-8")
        for pattern in (".env", ".venv/", "durable_store_sim/", "cache_overlays/", "work/", "*.sqlite3", "*.mp4", ".git/"):
            self.assertIn(pattern, content)

    def test_03_mem_diag_cgroup_v2_and_workflow_when_present(self) -> None:
        import tempfile
        from unittest.mock import patch
        import src.mem_diag as mem_diag

        with tempfile.TemporaryDirectory() as tmp:
            cg = Path(tmp)
            (cg / "memory.current").write_text(str(180 * 1024 * 1024), encoding="utf-8")
            (cg / "memory.peak").write_text(str(210 * 1024 * 1024), encoding="utf-8")
            (cg / "memory.events").write_text("low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\n", encoding="utf-8")
            with patch.object(mem_diag, "_CGROUP_ROOT", cg):
                snap = mem_diag.get_memory_snapshot()
            self.assertEqual(snap["cg_current_mib"], 180.0)
            self.assertEqual(snap["cg_peak_mib"], 210.0)
            self.assertEqual(snap["oom"], 0)
            self.assertEqual(snap["oom_kill"], 0)

        # In isolated backend-only Docker mounts, .github/ is intentionally excluded.
        wf_path = REPO_ROOT / ".github" / "workflows" / "backend-docker-validation.yml"
        if wf_path.is_file():
            wf_text = wf_path.read_text(encoding="utf-8")
            self.assertIn("staging/phase-3.5m-render", wf_text)
            self.assertIn("validation/phase-3.5i-docker", wf_text)


if __name__ == "__main__":
    unittest.main()
