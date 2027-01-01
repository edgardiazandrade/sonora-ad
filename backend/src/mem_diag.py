"""Lightweight, read-only memory and cgroup v2 diagnostics for staging (Fase 3.5M).

- Zero external dependencies (stdlib only).
- Never raises, never logs secrets, never exposed in public HTTP endpoints like /health.
- Reads Linux cgroup v2 counters when available (memory.current, memory.peak, memory.events)
  plus /proc/self/status (VmRSS, Threads) and direct child process RSS (never blindly summed).
"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

_CGROUP_ROOT = Path("/sys/fs/cgroup")
_PROC_ROOT = Path("/proc")
_BYTES_PER_MIB = 1024 * 1024


def _read_text_safe(path: Path) -> str | None:
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None
    return None


def _read_cgroup_int(name: str) -> int | None:
    raw = _read_text_safe(_CGROUP_ROOT / name)
    if not raw or raw == "max":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _read_cgroup_events() -> dict[str, int] | None:
    raw = _read_text_safe(_CGROUP_ROOT / "memory.events")
    if not raw:
        return None
    events: dict[str, int] = {}
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) == 2:
            try:
                events[parts[0]] = int(parts[1])
            except ValueError:
                continue
    return events or None


def _read_proc_status(pid: int | str) -> dict[str, Any]:
    raw = _read_text_safe(_PROC_ROOT / str(pid) / "status")
    info: dict[str, Any] = {}
    if not raw:
        return info
    for line in raw.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    info["rss_mib"] = round(int(parts[1]) / 1024.0, 2)
                except ValueError:
                    pass
        elif line.startswith("Threads:"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    info["threads"] = int(parts[1])
                except ValueError:
                    pass
        elif line.startswith("Name:"):
            parts = line.split(None, 1)
            if len(parts) == 2:
                info["name"] = parts[1].strip()[:40]
        elif line.startswith("PPid:"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    info["ppid"] = int(parts[1])
                except ValueError:
                    pass
    return info


def _list_process_rss_samples(self_pid: int) -> list[dict[str, Any]]:
    if not _PROC_ROOT.is_dir():
        return []
    samples: list[dict[str, Any]] = []
    try:
        for entry in _PROC_ROOT.iterdir():
            name = entry.name
            if not name.isdigit():
                continue
            pid = int(name)
            st = _read_proc_status(pid)
            if not st or "rss_mib" not in st:
                continue
            # Report self, parent, and direct children (never sum blindly due to shared pages)
            if pid == self_pid or st.get("ppid") == self_pid:
                samples.append(
                    {
                        "pid": pid,
                        "name": st.get("name", "?"),
                        "rss_mib": st["rss_mib"],
                        "threads": st.get("threads"),
                    }
                )
    except OSError:
        return samples
    samples.sort(key=lambda item: item["pid"])
    return samples[:8]


def _get_tmp_disk_usage() -> dict[str, float] | None:
    try:
        usage = shutil.disk_usage(tempfile.gettempdir())
        return {
            "tmp_used_mib": round(usage.used / _BYTES_PER_MIB, 1),
            "tmp_free_mib": round(usage.free / _BYTES_PER_MIB, 1),
        }
    except OSError:
        return None


def get_memory_snapshot() -> dict[str, Any]:
    """Return a compact, non-sensitive snapshot of memory, threads, and OOM counters."""
    snap: dict[str, Any] = {
        "ts": round(time.time(), 2),
        "pid": os.getpid(),
        "py_threads": threading.active_count(),
    }
    try:
        cg_cur = _read_cgroup_int("memory.current")
        cg_peak = _read_cgroup_int("memory.peak")
        cg_events = _read_cgroup_events()
        if cg_cur is not None:
            snap["cg_current_mib"] = round(cg_cur / _BYTES_PER_MIB, 2)
        if cg_peak is not None:
            snap["cg_peak_mib"] = round(cg_peak / _BYTES_PER_MIB, 2)
        if cg_events is not None:
            snap["oom"] = cg_events.get("oom", 0)
            snap["oom_kill"] = cg_events.get("oom_kill", 0)

        self_status = _read_proc_status("self")
        if "rss_mib" in self_status:
            snap["self_rss_mib"] = self_status["rss_mib"]
        if "threads" in self_status:
            snap["os_threads"] = self_status["threads"]

        procs = _list_process_rss_samples(snap["pid"])
        if procs:
            snap["procs"] = procs

        disk = _get_tmp_disk_usage()
        if disk is not None:
            snap.update(disk)
    except Exception:
        # Diagnostics must never affect application execution
        pass
    return snap


def log_memory_snapshot(
    stage: str,
    *,
    job_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Emit a single structured `[MEM_DIAG]` log line safe for Render/CI logs."""
    snap = get_memory_snapshot()
    try:
        parts = [f"[MEM_DIAG] stage={stage}"]
        if job_id:
            parts.append(f"job_id={str(job_id)[:32]}")
        for key in ("cg_current_mib", "cg_peak_mib", "self_rss_mib", "os_threads", "py_threads", "oom", "oom_kill", "tmp_free_mib"):
            if key in snap:
                parts.append(f"{key}={snap[key]}")
        if "procs" in snap:
            proc_txt = ",".join(
                f"{p['name']}:{p['pid']}={p['rss_mib']}MiB" for p in snap["procs"]
            )
            parts.append(f"procs=[{proc_txt}]")
        if extra:
            for k, v in extra.items():
                clean_k = str(k).replace(" ", "_")[:32]
                clean_v = str(v).replace("\n", " ").replace("\r", " ")[:64]
                parts.append(f"{clean_k}={clean_v}")
        print(" ".join(parts), flush=True)
    except Exception:
        pass
    return snap
