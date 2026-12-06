"""Proxy to the sandboxed OpenCode web server.

jupyter-server-proxy's supervised handlers always connect to `localhost`. The
bwopencode2 sandbox publishes on the user's own loopback address
`127.H1.H2.1` instead (see `n2snassistant.publish`), so this subclass points
the HTTP, event-stream and WebSocket paths there, and adds the server's
password as Basic auth (`opencode:<password>`), which the browser never sees.

The launcher is started once per Jupyter server, on first request, with:

    BWOPENCODE2_SERVE_PASSWORD=<random>      the password, env only
    BWOPENCODE2_SERVE_PORTS=<port>-<port>    one port, chosen here
    N2SN_CREDS_DIR=<creds_dir>               where the token holder writes
    bwopencode2 --serve-headless --serve-port <port> --n2c-token all

`--serve-headless` is the quiet variant of `--serve` (n2snscripts): no links or
password printed, a data directory of its own so the web server never shares a
SQLite database with a terminal session on another host.
"""

from __future__ import annotations

import asyncio
import base64
import random
import secrets
import socket
import sys
import urllib.parse

from jupyter_server_proxy.handlers import ProxyHandler, SuperviseAndProxyHandler
from tornado import web

from ..publish import publish_address
from .holder_client import HolderError

# OpenCode's server-sent event streams. jupyter-server-proxy streams a reply
# only when the request's Accept is exactly "text/event-stream" and otherwise
# waits for the whole body, which never ends; a browser asks for these with
# "*/*", so the page never got a first byte ("Can't reach this server").
EVENT_STREAM_PATHS = {"/api/event", "/global/event", "/event"}


def _is_jupyter_cookie(name: str) -> bool:
    return name == "_xsrf" or name.startswith(("jupyterhub-", "jupyter-", "__Host-jupyterhub"))


def backend_origin(headers, path: str, address: str, port: int) -> None:
    """OpenCode hands out a terminal's WebSocket ticket, and opens the terminal's
    WebSocket, only when the Origin of the request is its own Host (or
    loopback). Behind the router both name the Hub, so Origin and Host are set
    to the sandbox's address for those two requests; the same-origin check has
    already been made on the way in."""
    if path.endswith(("/connect-token", "/connect")) and "Origin" in headers:
        headers["Origin"] = f"http://{address}:{port}"
        headers["Host"] = f"{address}:{port}"


def free_port(address: str, port_range: str) -> int:
    """A port of `port_range` (LO-HI) that is free on `address` right now; the
    launcher checks again and refuses to start if it has been taken in between.
    The range stays below the kernel's ephemeral range, as bwopencode2's own
    does, so an outgoing connection never takes the port."""
    lo, hi = (int(x) for x in port_range.split("-", 1))
    ports = list(range(lo, hi + 1))
    random.shuffle(ports)
    for port in ports:
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((address, port))
            return port
        except OSError:
            continue
        finally:
            s.close()
    raise web.HTTPError(503, f"no free port in {port_range} on {address}")


async def restart_in(state: dict, config, path: str) -> None:
    """Stop the sandbox (if there is one) and make the next request start a new
    one, with a new password and port, in `path`."""
    async with state.setdefault("proc_lock", asyncio.Lock()):
        config.opencode_cwd = path
        proc = state.pop("proc", None)
        if proc is not None and hasattr(proc, "kill"):
            await proc.kill()
        if "password" in state:
            state["password"] = secrets.token_hex(24)
            if not config.opencode_port:
                state["port"] = free_port(state["address"], config.opencode_port_range)


class OpenCodeProxyHandler(SuperviseAndProxyHandler):
    name = "opencode"
    proxy_base = "opencode"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.mappath = {}

    def initialize(self, state, config):
        super().initialize(state)
        self.assistant = config
        if "password" not in state:
            state["password"] = secrets.token_hex(24)
            state["address"] = publish_address()
            state["port"] = (
                int(config.opencode_port)
                if config.opencode_port
                else free_port(state["address"], config.opencode_port_range)
            )
        self.host_allowlist = ["localhost", "127.0.0.1", state["address"]]

    # The address the sandbox publishes on, instead of localhost.
    @property
    def address(self) -> str:
        return self.state["address"]

    @property
    def port(self) -> int:
        return self.state["port"]

    def get_cmd(self):
        # jupyter-server-proxy starts the process in the Jupyter server's own
        # working directory; the launch module changes to the project directory
        # first (bwopencode2 binds it read-write and refuses / and $HOME).
        return [
            sys.executable,
            "-m",
            "n2snassistant.server.launch",
            self.assistant.opencode_cwd,
            *self.assistant.launcher,
            "--serve-headless",
            "--serve-port",
            str(self.port),
            "--n2c-token",
            "all",
        ]

    def get_env(self):
        env = {
            "BWOPENCODE2_SERVE_PASSWORD": self.state["password"],
            "BWOPENCODE2_SERVE_PORTS": f"{self.port}-{self.port}",
        }
        if self.assistant.creds_dir:
            env["N2SN_CREDS_DIR"] = self.assistant.creds_dir
            if self.assistant.token_file_env:
                env[self.assistant.token_file_env] = (
                    f"{self.assistant.creds_dir}/{self.assistant.signin_api}/token"
                )
        return env

    def get_timeout(self):
        return self.assistant.opencode_start_timeout

    def proxy_request_headers(self):
        # The Jupyter cookies (the Hub's OAuth cookie, the server's own, the
        # xsrf token) authenticate the user here; the sandbox must not see
        # them. OpenCode's own cookies, if any, pass.
        headers = super().proxy_request_headers()
        cookie = headers.get("Cookie")
        if cookie:
            kept = [
                c.strip()
                for c in cookie.split(";")
                if c.strip() and not _is_jupyter_cookie(c.strip().split("=", 1)[0])
            ]
            if kept:
                headers["Cookie"] = "; ".join(kept)
            else:
                del headers["Cookie"]
        backend_origin(headers, self.request.path, self.address, self.port)
        return headers

    def get_request_headers_override(self):
        cred = base64.b64encode(f"opencode:{self.state['password']}".encode()).decode("ascii")
        return {"Authorization": f"Basic {cred}"}

    def check_xsrf_cookie(self):
        """Cross-site request protection for cookie-authenticated requests.

        jupyter_server's own check wants an `_xsrf` token, which OpenCode's web
        UI does not send. Token-authenticated requests (the router) need no
        check; for a browser on the Hub's own host name the request must come
        from this origin (Fetch Metadata, else Origin or Referer), and a
        state-changing request without any of these is refused.
        """
        if getattr(self, "_token_authenticated", False):
            return
        if self.request.headers.get("Authorization", "").lower().startswith("token "):
            return
        headers = self.request.headers
        site = headers.get("Sec-Fetch-Site")
        if site in ("same-origin", "none"):
            return
        if site is None:
            source = headers.get("Origin") or headers.get("Referer")
            if source:
                if urllib.parse.urlparse(source).netloc == self.request.host:
                    return
            elif self.request.method in ("GET", "HEAD", "OPTIONS"):
                return
        raise web.HTTPError(403, "cross-site request refused")

    async def _http_ready_func(self, p):
        import aiohttp

        # Not "anything answers": the port could have been taken by another
        # process between the free-port check and the launcher's bind, and
        # the proxy would then send the password to it. /api/info answers 200
        # only with this session's password (401 without it), so a 200 here
        # is OpenCode and nothing else. The same check bwopencode2 --serve
        # makes. (/global/health is not an API: it serves the web UI's page.)
        url = f"http://{self.address}:{self.port}/api/info"
        headers = self.get_request_headers_override()
        async with aiohttp.ClientSession() as session:
            try:
                async with session.get(url, headers=headers, allow_redirects=False) as resp:
                    if resp.status != 200:
                        self.log.debug("opencode on %s answered %s", url, resp.status)
                        return False
                    try:
                        body = await resp.json(content_type=None)
                    except ValueError:
                        return False
                    return isinstance(body, dict)
            except aiohttp.ClientConnectionError:
                return False

    async def ensure_process(self):
        # The token holder creates the (empty) token files, and the launcher
        # bind-mounts them when the sandbox starts: the holder must be up
        # before the launcher, whether or not the user has signed in yet.
        if self.assistant.holder is not None and "proc" not in self.state:
            try:
                await self.assistant.holder.call("status")
            except HolderError as e:
                raise web.HTTPError(503, f"token holder unavailable: {e}") from None
        # simpervisor restarts the launcher itself when it exits with an error.
        # After a clean exit (the sandbox stopped on its own) jupyter-server-proxy
        # would keep the dead handle for the life of the server and every later
        # request would fail with 500: drop it, so this request starts a fresh
        # one with a new port and password.
        async with self.state["proc_lock"]:
            proc = self.state.get("proc")
            if proc is not None and not isinstance(proc, str) and not proc.running:
                self.log.warning("opencode launcher exited (rc=%s); restarting", proc.returncode)
                del self.state["proc"]
                self.state["password"] = secrets.token_hex(24)
                if not self.assistant.opencode_port:
                    self.state["port"] = free_port(self.address, self.assistant.opencode_port_range)
        await super().ensure_process()

    # Route everything to the publish address rather than localhost. The
    # intermediate classes (Named/LocalProxyHandler) only add `localhost`, so
    # they are skipped and ProxyHandler is called with the address directly.
    async def proxy(self, port, path):
        # `port` was read before ensure_process, which may have restarted the
        # launcher on another one: always use the current port.
        await self.ensure_process()
        if not path.startswith("/"):
            path = "/" + path
        if self.request.method == "GET" and path in EVENT_STREAM_PATHS:
            self.request.headers["Accept"] = "text/event-stream"
        return await ProxyHandler.proxy(self, self.address, self.port, path)

    async def open(self, path):
        await self.ensure_process()
        if not path.startswith("/"):
            path = "/" + path
        return await ProxyHandler.proxy_open(self, self.address, self.port, path)

    def write_error(self, status_code, **kwargs):
        if status_code == 500 and "exc_info" in kwargs:
            exc = kwargs["exc_info"][1]
            if isinstance(exc, web.HTTPError) and "could not start" in str(exc.log_message or ""):
                self.set_header("Content-Type", "text/plain; charset=utf-8")
                self.finish(
                    "The OpenCode server did not start in time. "
                    "Check the Jupyter server log, then reload this page.\n"
                )
                return
        super().write_error(status_code, **kwargs)
