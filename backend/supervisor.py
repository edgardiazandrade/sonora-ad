"""Supervisor ligero para el ciclo de vida de bgutil-ytdlp-pot-provider (Node.js) y Uvicorn."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

SHUTDOWN_REQUESTED = False


def _handle_signal(signum: int, _frame: object) -> None:
    global SHUTDOWN_REQUESTED
    print(f"[SUPERVISOR] Señal {signum} recibida; deteniendo servicios limpiamente...", flush=True)
    SHUTDOWN_REQUESTED = True


def _terminate_proc(proc: subprocess.Popen[bytes] | None, name: str, timeout: float = 6.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        print(f"[SUPERVISOR] Terminando {name} (PID {proc.pid})...", flush=True)
        proc.terminate()
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f"[SUPERVISOR] {name} no respondió a SIGTERM; forzando kill...", flush=True)
        proc.kill()
        proc.wait(timeout=3.0)
    except Exception as exc:
        print(f"[SUPERVISOR] Aviso al detener {name}: {exc}", flush=True)


def _start_bgutil(bgutil_entry: Path, host: str, port: str) -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    max_mb = os.getenv("BGUTIL_MAX_OLD_SPACE_MB", "192").strip() or "192"
    existing_node_opts = env.get("NODE_OPTIONS", "").strip()
    if "--max-old-space-size" not in existing_node_opts:
        env["NODE_OPTIONS"] = f"{existing_node_opts} --max-old-space-size={max_mb}".strip()

    node_bin = os.getenv("NODE_BIN", "node")
    cmd = [node_bin, str(bgutil_entry), "--host", host, "--port", port]
    print(f"[SUPERVISOR] Iniciando bgutil HTTP server en http://{host}:{port} (V8 max={max_mb}MB)...", flush=True)
    return subprocess.Popen(cmd, cwd=str(bgutil_entry.parent.parent), env=env)


def _wait_for_bgutil(host: str, port: str, max_wait_sec: float = 10.0) -> bool:
    deadline = time.monotonic() + max_wait_sec
    url = f"http://{host}:{port}/ping"
    while time.monotonic() < deadline and not SHUTDOWN_REQUESTED:
        try:
            with urllib.request.urlopen(url, timeout=1.5) as resp:
                if 200 <= resp.status < 300:
                    print(f"[SUPERVISOR] bgutil listo ({url} -> HTTP {resp.status}).", flush=True)
                    return True
        except Exception:
            time.sleep(0.4)
    print(f"[SUPERVISOR] Aviso: bgutil no respondió a {url} en {max_wait_sec:.0f}s; FastAPI arrancará en modo degradado.", flush=True)
    return False


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    external_pot = os.getenv("POT_PROVIDER_EXTERNAL", "0").strip().lower() in {"1", "true", "yes"}
    bgutil_entry = Path(os.getenv("BGUTIL_MAIN_JS", "/opt/bgutil/build/main.js"))
    bgutil_host = "127.0.0.1"
    bgutil_port = os.getenv("BGUTIL_PORT", "4416").strip() or "4416"
    api_port = os.getenv("PORT", "7860").strip() or "7860"

    bgutil_proc: subprocess.Popen[bytes] | None = None
    restart_count = 0
    next_restart_at = 0.0

    if not external_pot and bgutil_entry.is_file():
        bgutil_proc = _start_bgutil(bgutil_entry, bgutil_host, bgutil_port)
        _wait_for_bgutil(bgutil_host, bgutil_port, max_wait_sec=10.0)
    elif external_pot:
        print(
            f"[SUPERVISOR] Modo proveedor externo activo (POT_PROVIDER_URL={os.getenv('POT_PROVIDER_URL', 'n/a')}).",
            flush=True,
        )
    else:
        print(f"[SUPERVISOR] Aviso: no se encontró {bgutil_entry}; iniciando solo Uvicorn.", flush=True)

    uvicorn_cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "server:app",
        "--host",
        "0.0.0.0",
        "--port",
        api_port,
    ]
    print(f"[SUPERVISOR] Iniciando Uvicorn en 0.0.0.0:{api_port}...", flush=True)
    uvicorn_proc = subprocess.Popen(uvicorn_cmd)

    exit_code = 0
    try:
        while not SHUTDOWN_REQUESTED:
            uv_rc = uvicorn_proc.poll()
            if uv_rc is not None:
                print(f"[SUPERVISOR] Uvicorn finalizó con código {uv_rc}.", flush=True)
                exit_code = uv_rc
                break

            if not external_pot and bgutil_entry.is_file():
                now = time.monotonic()
                if bgutil_proc is not None:
                    bg_rc = bgutil_proc.poll()
                    if bg_rc is not None:
                        restart_count += 1
                        backoff = min(30.0, float(2 ** min(restart_count, 5)))
                        print(
                            f"[SUPERVISOR] bgutil cayó (código {bg_rc}); reinicio #{restart_count} programado en {backoff:.0f}s.",
                            flush=True,
                        )
                        bgutil_proc = None
                        next_restart_at = now + backoff
                elif now >= next_restart_at:
                    bgutil_proc = _start_bgutil(bgutil_entry, bgutil_host, bgutil_port)
                    if _wait_for_bgutil(bgutil_host, bgutil_port, max_wait_sec=8.0):
                        restart_count = 0

            time.sleep(1.0)
    finally:
        _terminate_proc(uvicorn_proc, "Uvicorn")
        _terminate_proc(bgutil_proc, "bgutil")
        print("[SUPERVISOR] Apagado completo sin procesos huérfanos.", flush=True)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
