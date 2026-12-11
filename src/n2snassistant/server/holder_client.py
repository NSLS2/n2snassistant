"""The Jupyter server's side of the token holder: starts the child process and
talks the line protocol to it (see `holder.py`)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import subprocess
import sys

from .holder import CONNECTION_TIMEOUT, ENTRA_TIMEOUT


class HolderError(Exception):
    pass


class TokenHolderClient:
    """Owns one holder child. Calls are serialised; the socket I/O is blocking
    and runs in the default executor so the server's loop is never held."""

    def __init__(self, settings: dict, log: logging.Logger, timeout: float | None = None):
        self._settings = settings
        self._log = log
        # One call may make one token request per scope plus the code
        # redemption; a timeout here kills the holder and the refresh token
        # with it, so it is generous. The holder's own per-request timeout
        # (holder.ENTRA_TIMEOUT) keeps a single slow Entra call bounded.
        if timeout is None:
            timeout = (len(settings.get("scopes") or {}) + 2) * ENTRA_TIMEOUT + 10
            # A call may reach the router once per provider (a logout revokes each).
            providers = (settings.get("connections") or {}).get("providers") or {}
            timeout += CONNECTION_TIMEOUT * len(providers)
        self._timeout = timeout
        self._proc: subprocess.Popen | None = None
        self._sock: socket.socket | None = None
        self._lock = asyncio.Lock()

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _start(self) -> None:
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        # Only what the holder needs to reach Entra: the proxy settings and
        # locale. No tokens, no Jupyter variables.
        env = {
            k: v
            for k, v in os.environ.items()
            if k.lower() in ("http_proxy", "https_proxy", "no_proxy", "lang", "lc_all")
            or k in ("PATH", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE")
        }
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        # -I: no user site-packages, no PYTHON* variables, no current directory
        # on the module path, so nothing the user (or a program of theirs)
        # drops on the search path runs inside the holder.
        self._proc = subprocess.Popen(
            [sys.executable, "-I", "-m", "n2snassistant.server.holder", str(child.fileno())],
            pass_fds=[child.fileno()],
            env=env,
            stdin=subprocess.DEVNULL,
            close_fds=True,
        )
        child.close()
        parent.settimeout(self._timeout)
        self._sock = parent
        self._file = parent.makefile("rb")
        reply = self._call_sync({"op": "configure", **self._settings})
        if not reply.get("ok"):
            raise HolderError(f"holder refused configuration: {reply}")
        self._log.info("token holder started (pid %s)", self._proc.pid)

    def _call_sync(self, req: dict) -> dict:
        self._sock.sendall(json.dumps(req).encode("utf-8") + b"\n")
        line = self._file.readline()
        if not line:
            raise HolderError("token holder closed the connection")
        return json.loads(line)

    async def call(self, op: str, **fields) -> dict:
        async with self._lock:
            loop = asyncio.get_running_loop()
            try:
                if not self.alive:
                    self._close()
                    await loop.run_in_executor(None, self._start)
                return await loop.run_in_executor(None, self._call_sync, {"op": op, **fields})
            except (OSError, HolderError, ValueError) as e:
                self._log.warning("token holder call %s failed: %s", op, e)
                self._close()
                raise HolderError(str(e)) from None

    def _close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                self._proc.kill()
        self._proc = None

    def stop(self) -> None:
        self._close()
