#!/usr/bin/env python3
"""Lifecycle hooks server for a Lambda MicroVM image (reference version).

This process is PID 1, so it also reaps orphans and starts ttyd (fallback
terminal) and the S3 Files watchdog as its own children. The last path segment
of a POST names the hook: ready, validate, run, resume, suspend, terminate.
Settings come from environment variables. Standard library only.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("hooks")

PORT = int(os.environ.get("HOOKS_PORT", "9000"))
TTYD_PORT = int(os.environ.get("TTYD_PORT", "8080"))
FS_ID_ENV = os.environ.get("S3_FILES_FS_ID", "")
MOUNT_POINT = os.environ.get("MOUNT_POINT", "/home/coder")
STATE_DIR = Path(os.environ.get("STATE_DIR", "/opt/bench/state"))
MOUNT_STATE_FILE = STATE_DIR / "mount_state.json"
PROJECT_STATE_FILE = STATE_DIR / "project.json"
VALIDATE_MARKER = Path(
    os.environ.get("VALIDATE_MARKER", str(STATE_DIR / "validate.done"))
)
TTYD_UID = int(os.environ.get("TTYD_UID", "1000"))
TTYD_GID = int(os.environ.get("TTYD_GID", "1000"))

# The run hook times out at 60s. The mount gets 50s, leaving 10s of headroom.
MOUNT_TIMEOUT_S = 50
REQUIRED_BINARIES = ["python3", "tmux", "ttyd", "mount.s3files"]

# A bare access point id (fsap-<hex>), or the full ARN that ends in it.
_AP_RE = re.compile(
    r"^(?:arn:aws[-a-z]*:s3files:[a-z0-9-]*:[^:]*:file-system/fs-[0-9a-f]+/"
    r"access-point/)?(fsap-[0-9a-f]+)$"
)
# A bare file system id (fs-<hex>), or the full ARN that ends in it. In
# CloudFormation, Ref on AWS::S3Files::FileSystem returns the ARN.
_FS_RE = re.compile(
    r"^(?:arn:aws[-a-z]*:s3files:[a-z0-9-]*:[^:]*:file-system/)?(fs-[0-9a-f]+)$"
)

# Held around every waitpid. The reaper must never collect a child that a Popen
# call still waits on, or that call sees ECHILD and reports success.
_wait_lock = threading.Lock()
_children: dict[str, subprocess.Popen] = {}
_validate_thread: threading.Thread | None = None


def run_cmd(argv: list[str], timeout: int) -> tuple[int, str, str]:
    """Run argv (never through a shell). On timeout, kill the whole process group."""
    with _wait_lock:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # The mount helper forks a proxy. Killing only the parent leaves it running.
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise
    return proc.returncode, out, err


def _start_child(name: str, argv: list[str]) -> None:
    """Start a long-lived child in its own session, unless it already runs."""
    with _wait_lock:
        proc = _children.get(name)
        if proc is not None and proc.poll() is None:
            return
        _children[name] = subprocess.Popen(
            argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    log.info("started %s (pid %d)", name, _children[name].pid)


def _reap_orphans() -> None:
    """Collect children that nobody waits for, such as orphaned proxies."""
    while True:
        time.sleep(2)
        with _wait_lock:
            try:
                while os.waitpid(-1, os.WNOHANG)[0] != 0:
                    pass
            except ChildProcessError:
                pass  # no children at all


# ── Input checks and saved state ─────────────────────────────────────────


def parse_payload(body: bytes) -> dict[str, Any]:
    """Return the JSON object in a hook body, or {} for an empty body."""
    if not body:
        return {}
    data = json.loads(body)  # a JSONDecodeError is a ValueError
    if not isinstance(data, dict):
        raise ValueError("hook payload must be a JSON object")
    return data


def access_point_id(raw: object) -> str:
    match = _AP_RE.match(str(raw or ""))
    if match is None:
        raise ValueError("access point must be fsap-<hex> or its ARN")
    return match.group(1)


def file_system_id(candidate: object) -> str:
    match = _FS_RE.match(str(candidate or FS_ID_ENV))
    if match is None:
        raise ValueError("file system id must be fs-<hex> or its ARN")
    return match.group(1)


def save_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def load_mount_state() -> dict[str, str]:
    try:
        return json.loads(MOUNT_STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


# ── Mount, terminal, watchdog ────────────────────────────────────────────


def mount_s3files(access_point: str, fs_id: str) -> None:
    """Mount the S3 Files access point at MOUNT_POINT. Raises on failure."""
    Path(MOUNT_POINT).mkdir(parents=True, exist_ok=True)
    argv = ["mount", "-t", "s3files", "-o", f"accesspoint={access_point}"]
    rc, _out, err = run_cmd([*argv, fs_id, MOUNT_POINT], MOUNT_TIMEOUT_S)
    if rc != 0:
        raise RuntimeError(f"mount failed (rc={rc}): {err.strip()}")
    watchdog = shutil.which("amazon-efs-mount-watchdog")
    if watchdog is None:
        log.warning("amazon-efs-mount-watchdog not found; proxy recovery is off")
    else:
        _start_child("watchdog", [watchdog])


def unmount() -> None:
    """Lazy unmount. Failures are logged, so suspend and terminate still succeed."""
    try:
        rc, _out, err = run_cmd(["umount", "-l", MOUNT_POINT], 20)
    except subprocess.TimeoutExpired:
        log.warning("umount timed out")
        return
    if rc != 0:
        log.warning("umount failed: %s", err.strip())


def start_ttyd() -> None:
    """Fallback terminal: ttyd serves a login bash in the workspace."""
    if shutil.which("ttyd") is None:
        log.error("ttyd not found; no fallback terminal")
        return
    Path(MOUNT_POINT).mkdir(parents=True, exist_ok=True)
    argv = ["ttyd", "--port", str(TTYD_PORT), "--writable", "--cwd", MOUNT_POINT]
    ident = ["--uid", str(TTYD_UID), "--gid", str(TTYD_GID)]
    _start_child("ttyd", [*argv, *ident, "bash", "-l"])


# ── Hook handlers ────────────────────────────────────────────────────────


def handle_ready(_payload: dict[str, Any]) -> dict[str, Any]:
    missing = [b for b in REQUIRED_BINARIES if shutil.which(b) is None]
    if missing:
        return {"status": "unhealthy", "missing": missing}
    if not VALIDATE_MARKER.exists():
        if _validate_thread is not None and _validate_thread.is_alive():
            return {"status": "validating"}
        # The platform can skip validate. Write the marker so ready does not hang.
        save_json(VALIDATE_MARKER, {"ok": True})
    return {"status": "healthy"}


def cold_path_walk() -> None:
    """Warm the S3 Files proxy before the first real mount.

    The first mount is slow because the proxy sets up TLS. This mount uses a
    fake access point and is expected to fail. Only its effect on the proxy
    matters, so the return code is ignored.
    """
    try:
        if FS_ID_ENV:
            Path("/mnt/validate-bogus").mkdir(parents=True, exist_ok=True)
            bogus = ["mount", "-t", "s3files", "-o", "accesspoint=fsap-probe0cafe"]
            run_cmd(
                [*bogus, file_system_id(FS_ID_ENV), "/mnt/validate-bogus"],
                MOUNT_TIMEOUT_S,
            )
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        log.warning("cold-path walk error (ignored): %s", exc)
    save_json(VALIDATE_MARKER, {"ok": True})
    log.info("cold-path walk done")


def handle_validate(_payload: dict[str, Any]) -> dict[str, Any]:
    """Start the walk in a thread. Answer 503 until the marker exists."""
    global _validate_thread
    if VALIDATE_MARKER.exists():
        return {"status": "validated"}
    if _validate_thread is None or not _validate_thread.is_alive():
        _validate_thread = threading.Thread(target=cold_path_walk, daemon=True)
        _validate_thread.start()
    return {"status": "validating"}


def _mount_and_remember(access_point: object, fs_id: object) -> str | None:
    """Mount, then save the inputs. A failure is logged and returns None."""
    try:
        ap = access_point_id(access_point)
        fs = file_system_id(fs_id)
        mount_s3files(ap, fs)
        save_json(MOUNT_STATE_FILE, {"accessPoint": ap, "fsId": fs})
        return MOUNT_POINT
    except Exception as exc:  # a failed mount must not stop the shell from starting
        log.error("S3 Files mount failed, continuing without workspace: %s", exc)
        return None


def handle_run(payload: dict[str, Any]) -> dict[str, Any]:
    keep = {k: payload[k] for k in ("filesystemId", "accessPointArn") if k in payload}
    save_json(PROJECT_STATE_FILE, keep)
    mounted = _mount_and_remember(
        payload.get("accessPointArn"), payload.get("filesystemId")
    )
    start_ttyd()
    return {"status": "ok", "mounted": mounted}


def handle_resume(payload: dict[str, Any]) -> dict[str, Any]:
    saved = load_mount_state()
    mounted = _mount_and_remember(
        payload.get("accessPointArn") or saved.get("accessPoint"),
        payload.get("filesystemId") or saved.get("fsId"),
    )
    start_ttyd()
    return {"status": "ok", "mounted": mounted}


def handle_unmount(_payload: dict[str, Any]) -> dict[str, Any]:
    """Shared by the suspend and terminate hooks."""
    unmount()
    return {"status": "ok", "unmounted": MOUNT_POINT}


HOOKS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "ready": handle_ready,
    "validate": handle_validate,
    "run": handle_run,
    "resume": handle_resume,
    "suspend": handle_unmount,
    "terminate": handle_unmount,
}


# ── HTTP and process lifecycle ───────────────────────────────────────────


class HooksHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 (stdlib naming)
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length) if length else b""
        hook = self.path.rstrip("/").split("/")[-1]
        log.info("hook %s (%d bytes)", hook, len(body))
        handler = HOOKS.get(hook)
        if handler is None:
            self._send_json(404, {"error": f"unknown hook: {hook}"})
            return
        try:
            result = handler(parse_payload(body))
        except ValueError as exc:  # a malformed payload from the platform
            self._send_json(400, {"error": str(exc)})
            return
        except Exception as exc:
            log.exception("hook %s failed", hook)
            self._send_json(500, {"error": str(exc), "hook": hook})
            return
        code = 503 if result.get("status") in ("validating", "unhealthy") else 200
        self._send_json(code, result)

    def _send_json(self, code: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _shutdown(signum: int, _frame: object) -> None:
    """Stop our children, then exit. No lock here: this runs in the main thread."""
    log.info("signal %d, stopping children", signum)
    for proc in list(_children.values()):
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass  # already exited
    sys.exit(0)


def main() -> None:
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    threading.Thread(target=_reap_orphans, daemon=True).start()
    server = HTTPServer(("0.0.0.0", PORT), HooksHandler)
    log.info("hooks server listening on port %d (PID 1)", PORT)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
