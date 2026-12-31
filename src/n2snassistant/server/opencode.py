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
    bwopencode2 --serve-headless --serve-port <port> --n2c-token all [--bwprofile NAME]
        [--opencode2-dir <opencode_versions_dir>/<version>]

`--serve-headless` is the quiet variant of `--serve` (n2snscripts): no links or
password printed, a data directory of its own so the web server never shares a
SQLite database with a terminal session on another host.
"""

from __future__ import annotations

import asyncio
import base64
import os
import random
import secrets
import socket
import struct
import sys
import urllib.parse

from jupyter_server_proxy.handlers import ProxyHandler, SuperviseAndProxyHandler
from tornado import web

from ..publish import publish_address
from ..urls import response_header, without_token, without_token_url
from .holder_client import HolderError
from .settings import opencode_version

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
    does, so an outgoing connection never takes the port. When every port of
    the range is taken (other users on the node may listen there too), the
    kernel picks one; the listener check still guards the password."""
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
    with socket.socket() as s:
        try:
            s.bind((address, 0))
        except OSError as e:
            raise web.HTTPError(503, f"no free port on {address}: {e}") from None
        return s.getsockname()[1]


def listener_uids(address: str, port: int) -> set[int] | None:
    """The user ids of the sockets listening on `address:port` or on every
    address, from /proc/net/tcp (an OSError when it cannot be read). None on
    systems without it (macOS, for development only: see unverified_listener)."""
    if sys.platform != "linux":
        return None
    with open("/proc/net/tcp") as f:
        rows = f.read().splitlines()[1:]
    wanted = (
        f"{struct.unpack('=I', socket.inet_aton(address))[0]:08X}:{port:04X}",
        f"00000000:{port:04X}",
    )
    uids = set()
    for row in rows:
        fields = row.split()
        if len(fields) > 7 and fields[3] == "0A" and fields[1] in wanted:
            uids.add(int(fields[7]))
    return uids


async def stop_in(state: dict) -> None:
    """Stop the sandbox (if there is one): the next request starts a new one,
    after the checks of ensure_process."""
    async with state.setdefault("proc_lock", asyncio.Lock()):
        state.pop("may_start", None)
        state.pop("opencode_version", None)
        state.pop("opencode_choice", None)
        proc = state.pop("proc", None)
        if proc is not None and hasattr(proc, "kill"):
            await proc.kill()


async def restart_in(state: dict, config, profile) -> None:
    """Stop the sandbox (if there is one) and make the next request start a new
    one, with a new password and port, with `profile`."""
    async with state.setdefault("proc_lock", asyncio.Lock()):
        config.opencode_cwd, config.opencode_profile = profile.path, profile.name
        state.pop("may_start", None)
        state.pop("opencode_version", None)
        state.pop("opencode_choice", None)
        proc = state.pop("proc", None)
        if proc is not None and hasattr(proc, "kill"):
            await proc.kill()
        if "password" in state:
            if not config.opencode_port:
                state["port"] = free_port(state["address"], config.opencode_port_range)
            state["password"] = secrets.token_hex(24)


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
            # All three at once, once a port is found: "password" marks the
            # state as complete.
            address = publish_address()
            port = (
                int(config.opencode_port)
                if config.opencode_port
                else free_port(address, config.opencode_port_range)
            )
            state.update(address=address, port=port, password=secrets.token_hex(24))
        self.host_allowlist = ["localhost", "127.0.0.1", state["address"]]

    # The address the sandbox publishes on, instead of localhost.
    @property
    def address(self) -> str:
        return self.state["address"]

    @property
    def port(self) -> int:
        return self.state["port"]

    def get_cmd(self):
        # jupyter-server-proxy calls this under the lock, just before it starts
        # the launcher: only after may_start since the last stop.
        if not self.state.get("may_start"):
            raise web.HTTPError(
                503, "the sandbox was stopped (sign-out or profile switch); try again"
            )
        # jupyter-server-proxy starts the process in the Jupyter server's own
        # working directory; the launch module changes to the project directory
        # first (bwopencode2 binds it read-write and refuses / and $HOME). The
        # launcher reads the profile itself, changes to its directory (the
        # same one) and mounts its extra paths.
        profile = self.assistant.opencode_profile
        # Read at every start, so a change applies without restarting the server.
        version, note = opencode_version(self.assistant.opencode_versions_dir)
        if note:
            self.log.warning("n2snassistant: %s; starting the default OpenCode", note)
        self.state["opencode_choice"] = version
        # -I: Python looks for the module only in the installed packages, not
        # in the working directory or PYTHON* variables, before launch removes
        # the Hub credentials (the holder is started the same way).
        return [
            sys.executable,
            "-I",
            "-m",
            "n2snassistant.server.launch",
            self.assistant.opencode_cwd,
            *self.assistant.launcher,
            "--serve-headless",
            "--serve-port",
            str(self.port),
            "--n2c-token",
            "all",
            *(["--bwprofile", profile] if profile else []),
            *(
                ["--opencode2-dir", os.path.join(self.assistant.opencode_versions_dir, version)]
                if version
                else []
            ),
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
        if self.assistant.redirect_uri:
            # The router's own address, for the assistant-info plugin's buttons.
            parsed = urllib.parse.urlparse(self.assistant.redirect_uri)
            env["N2SN_ROUTER_URL"] = f"{parsed.scheme}://{parsed.netloc}"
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

    def listener_is_ours(self) -> bool:
        try:
            uids = listener_uids(self.address, self.port)
        except OSError as e:
            self.log.warning(
                "cannot tell who listens on the port (%s); the password is not sent", e
            )
            return False
        if uids is None:
            if not self.assistant.unverified_listener:
                self.log.warning(
                    "cannot tell who listens on the port on this system; the password is not sent"
                )
            return bool(self.assistant.unverified_listener)
        if uids and uids != {os.getuid()}:
            self.log.warning(
                "port %s on %s is listened on by uids %s, not only this user; "
                "the password is not sent",
                self.port,
                self.address,
                sorted(uids),
            )
        return uids == {os.getuid()}

    def check_listener(self) -> None:
        # The readiness check runs once, but simpervisor restarts a launcher
        # that exits with an error on the same port with the same password,
        # and forwards again without it: so every request checks.
        if not self.listener_is_ours():
            raise web.HTTPError(503, "the OpenCode server is not listening (yet)")

    async def _http_ready_func(self, p):
        import aiohttp

        # The port was free when it was chosen and the launcher binds it a moment
        # later; another process could take it in between, and the password in
        # the request below would go to that process. So nothing is sent until
        # the listener on the port is ours: the sandbox publishes through a
        # process of the same user, and another user's cannot be that. Then
        # /api/info answers 200 only with this session's password (401 without
        # it), as bwopencode2 --serve checks too. (/global/health is not an
        # API: it serves the web UI's page.)
        if not self.listener_is_ours():
            return False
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
                    if not isinstance(body, dict):
                        return False
                    # Shown on the router's Server page; /api/info is marked
                    # experimental in OpenCode 2.5.1, so it may go missing.
                    # Kept with the launcher's pid: simpervisor restarts a
                    # failed launcher without this check, and that one may run
                    # another OpenCode.
                    version = body.get("version")
                    self.state["opencode_version"] = (
                        getattr(self.state.get("proc"), "pid", None),
                        version if isinstance(version, str) else None,
                    )
                    return True
            except aiohttp.ClientConnectionError:
                return False

    async def ensure_process(self):
        # Every start of the launcher, under the lock: the sign-in first (see
        # may_start), then a port that is free now (chosen at the first request,
        # it may have been taken since). simpervisor restarts the launcher
        # itself when it exits with an error. After a clean exit (the sandbox
        # stopped on its own) jupyter-server-proxy would keep the dead handle
        # for the life of the server and every later request would fail with
        # 500: drop it, so this request starts a fresh one with a new password.
        async with self.state["proc_lock"]:
            proc = self.state.get("proc")
            dead = proc is not None and not isinstance(proc, str) and not proc.running
            if proc is None or dead:
                await self.may_start()
                if dead:
                    self.log.warning(
                        "opencode launcher exited (rc=%s); restarting", proc.returncode
                    )
                    # simpervisor may be about to restart it itself: stop it, or it
                    # would run on outside the state, where stop_in cannot reach it.
                    if hasattr(proc, "kill"):
                        await proc.kill()
                    del self.state["proc"]
                    self.state["password"] = secrets.token_hex(24)
                if not self.assistant.opencode_port:
                    self.state["port"] = free_port(self.address, self.assistant.opencode_port_range)
        await super().ensure_process()

    async def may_start(self):
        """The token holder creates the (empty) token files, and the launcher
        bind-mounts them when the sandbox starts: the holder must be up before
        the launcher. Where the sign-in is required, the sandbox starts only
        once it is done: a new job is signed out, and a request that is not a
        page load (an API call, a WebSocket) must not reach a sandbox the
        router has not let the user into yet."""
        holder = self.assistant.holder
        if holder is not None:
            try:
                status = await holder.call("status")
            except HolderError as e:
                raise web.HTTPError(503, f"token holder unavailable: {e}") from None
            if self.assistant.require_signin and not status.get("signed_in"):
                raise web.HTTPError(403, "sign in to the assistant first, from its start page")
        # Read by get_cmd, at the start itself; stop_in and restart_in clear it,
        # so a request that saw a running sandbox before a sign-out cannot start
        # the next one without this check.
        self.state["may_start"] = True

    def get_client_uri(self, protocol, host, port, proxied_path):
        # A Hub or Jupyter token in the URL has done its job here (the request
        # is authenticated); OpenCode, in the sandbox, must not see it.
        uri = super().get_client_uri(protocol, host, port, proxied_path)
        query = self.request.query
        if not query:
            return uri
        uri = uri[: -len(query) - 1]  # the "?" + query the parent appended
        query = without_token(query)
        return f"{uri}?{query}" if query else uri

    # Route everything to the publish address rather than localhost. The
    # intermediate classes (Named/LocalProxyHandler) only add `localhost`, so
    # they are skipped and ProxyHandler is called with the address directly.
    async def prepare(self, *args, **kwargs):
        await super().prepare(*args, **kwargs)
        # Only the router's requests, with the user's Hub token: a browser
        # with the Hub cookie would run OpenCode's pages (which code in the
        # sandbox can replace) on the Hub's host name, with the user's Jupyter
        # server, terminals included, outside the sandbox.
        if not getattr(self, "_token_authenticated", False):
            raise web.HTTPError(403, "OpenCode is reached through the assistant's own address")
        if self.request.headers.get("Service-Worker", "").lower() == "script":
            raise web.HTTPError(403, "not a service worker")

    # jupyter-server-proxy copies OpenCode's response headers with these
    # (urls.DROPPED_RESPONSE_HEADERS); Jupyter's own cookies use set_cookie.
    def set_header(self, name, value):
        value = response_header(name, value)
        if value is not None:
            super().set_header(name, value)

    def add_header(self, name, value):
        value = response_header(name, value)
        if value is not None:
            super().add_header(name, value)

    def drop_url_token(self) -> None:
        # The Referer can carry the same token as the URL.
        referer = self.request.headers.get("Referer")
        if referer:
            self.request.headers["Referer"] = without_token_url(referer)

    async def proxy(self, port, path):
        # `port` was read before ensure_process, which may have restarted the
        # launcher on another one: always use the current port.
        await self.ensure_process()
        self.check_listener()
        self.drop_url_token()
        if not path.startswith("/"):
            path = "/" + path
        if self.request.method == "GET" and path in EVENT_STREAM_PATHS:
            self.request.headers["Accept"] = "text/event-stream"
        return await ProxyHandler.proxy(self, self.address, self.port, path)

    async def open(self, path):
        await self.ensure_process()
        self.check_listener()
        self.drop_url_token()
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
