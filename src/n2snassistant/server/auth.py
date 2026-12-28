"""Sign-in and status endpoints of the server extension, under
`{base_url}/assistant/`. The router on the Hub host calls them with the user's
own Hub token; they are plain JSON APIs, never shown to a browser directly.

    POST /assistant/auth/start   {"user": "<hub user>"}
         -> {"authorize_url": ..., "state": ...}
    POST /assistant/auth/finish  {"code": ..., "state": ...}
         -> {"ok": true, "account": ...} | {"ok": false, "error": ...}
    GET  /assistant/status
         -> {"signed_in": ..., "account": ..., "tokens": ..., "opencode": {...}}
    GET  /assistant/usage
         -> {"ok": true, "usage": {...}} | {"ok": false, "error": ...}
    POST /assistant/auth/logout  -> {"ok": true}
    POST /assistant/connections/<provider>/start    -> {"authorize_url": ..., "state": ...}
    POST /assistant/connections/<provider>/finish   {"code": ..., "state": ...}
         -> {"ok": true, "login": ...} | {"ok": false, "error": ...}
    POST /assistant/connections/<provider>/refresh  -> {"ok": true} (renew now) | {"ok": false, ...}
    POST /assistant/connections/<provider>/logout   -> {"ok": true}

The connection endpoints exist for the providers that are configured (github, slack, m365);
the status then carries a `connections` section, one entry per provider:
{"connected", "login", "expires_at", "error"}.
"""

from __future__ import annotations

import json

from jupyter_server.base.handlers import APIHandler
from tornado import web

from .. import __version__
from .holder_client import HolderError
from .opencode import restart_in, stop_in
from .settings import DEFAULT, Profile, opencode_version, read_profiles, remember, shown, usable


class _AssistantAPI(APIHandler):
    def initialize(self, config, state):
        self.assistant = config
        self.opencode_state = state

    @property
    def holder(self):
        return self.assistant.holder

    def body(self) -> dict:
        if not self.request.body:
            return {}
        try:
            data = json.loads(self.request.body)
        except ValueError:
            raise web.HTTPError(400, "body must be JSON") from None
        if not isinstance(data, dict):
            raise web.HTTPError(400, "body must be a JSON object")
        return data

    def current_user_name(self) -> str:
        user = self.current_user
        if isinstance(user, dict):
            return user.get("name", "")
        return getattr(user, "username", "") or getattr(user, "name", "")

    async def holder_call(self, op: str, **fields) -> dict:
        if self.holder is None:
            raise web.HTTPError(404, "the sign-in is not enabled on this server")
        try:
            return await self.holder.call(op, **fields)
        except HolderError as e:
            raise web.HTTPError(503, f"token holder unavailable: {e}") from None


class AuthStartHandler(_AssistantAPI):
    @web.authenticated
    async def post(self):
        self.body()
        # The account the tokens must belong to is the authenticated Hub user
        # of this request, never a name the caller supplies.
        user = self.current_user_name()
        if not user:
            raise web.HTTPError(403, "no authenticated user")
        reply = await self.holder_call("begin", expected_user=user)
        self.finish(json.dumps(reply))


class AuthFinishHandler(_AssistantAPI):
    @web.authenticated
    async def post(self):
        data = self.body()
        code, state = data.get("code"), data.get("state")
        if not isinstance(code, str) or not isinstance(state, str) or not code or not state:
            raise web.HTTPError(400, "code and state are required")
        reply = await self.holder_call("finish", code=code, state=state)
        if not reply.get("ok"):
            self.set_status(400)
        self.finish(json.dumps(reply))


class AuthLogoutHandler(_AssistantAPI):
    @web.authenticated
    async def post(self):
        # Signed out: no sandbox until the next sign-in (ensure_process), also
        # when the holder cannot be reached or there is none.
        reply = {"ok": True}
        try:
            if self.holder is not None:
                reply = await self.holder_call("logout")
        finally:
            await stop_in(self.opencode_state)
        self.finish(json.dumps(reply))


class StatusHandler(_AssistantAPI):
    @web.authenticated
    async def get(self):
        if self.holder is None:
            reply = {"signed_in": False, "account": None, "tokens": {}, "last_error": None}
        else:
            reply = await self.holder_call("status")
        proc = self.opencode_state.get("proc")
        reply["version"] = __version__
        pid, version = self.opencode_state.get("opencode_version", (None, None))
        if pid is None or getattr(proc, "pid", None) != pid:
            version = None
        next_choice, next_note = opencode_version(self.assistant.opencode_versions_dir)
        running = proc is not None and getattr(proc, "running", True)
        reply["opencode"] = {
            "running": running,
            "port": self.opencode_state.get("port"),
            "address": self.opencode_state.get("address"),
            "version": version,
            # The user's choice the running sandbox started with ("": the
            # default; None: not started), and the one the next start takes.
            "choice": self.opencode_state.get("opencode_choice") if running else None,
            "next_choice": next_choice,
            "next_note": next_note,
        }
        reply["signin_required"] = self.assistant.require_signin
        profiles, note = read_profiles(self.assistant.site_cwd)
        reply["project_dir"] = {
            "profile": self.assistant.opencode_profile,
            "path": shown(self.assistant.opencode_cwd),
            "default_path": shown(self.assistant.site_cwd),
            "note": note or self.assistant.cwd_note,
            "choices": [
                {"name": p.name, "path": shown(p.path), "refused": p.refused} for p in profiles
            ],
        }
        self.finish(json.dumps(reply))


class UsageHandler(_AssistantAPI):
    """The user's AI gateway usage, asked by the token holder (see holder.py)."""

    @web.authenticated
    async def get(self):
        if self.holder is None:
            reply = {"ok": False, "error": "not_configured"}
        else:
            reply = await self.holder_call("usage")
        self.finish(json.dumps(reply))


class ProjectHandler(_AssistantAPI):
    """Start the sandbox with another of the user's profiles: the sandbox is
    stopped and the next request to OpenCode starts it with that profile."""

    @web.authenticated
    async def post(self):
        wanted = self.body().get("profile")
        if wanted == DEFAULT:
            # No profile: the site's directory, and no --bwprofile.
            match = Profile("", self.assistant.site_cwd)
        else:
            profiles, _ = read_profiles(self.assistant.site_cwd)
            match = next((p for p in usable(profiles) if p.name == wanted), None)
        if match is None:
            raise web.HTTPError(400, "not one of your usable profiles")
        if match.name != self.assistant.opencode_profile:
            await restart_in(self.opencode_state, self.assistant, match)
            try:
                remember(match.name or DEFAULT)
            except OSError as e:
                self.log.warning("n2snassistant: cannot remember the profile: %s", e)
        self.finish(json.dumps({"profile": wanted}))


class ConnectionHandler(_AssistantAPI):
    """The connection endpoints: the provider and the operation come from the path."""

    @web.authenticated
    async def post(self, provider, action):
        fields = {}
        if action == "start":
            # Who the Hub says this is, so a direct (Entra) connection can refuse another account.
            fields = {"expected_user": self.current_user_name()}
        if action == "finish":
            data = self.body()
            code, state = data.get("code"), data.get("state")
            if not isinstance(code, str) or not isinstance(state, str) or not code or not state:
                raise web.HTTPError(400, "code and state are required")
            fields = {"code": code, "state": state}
        op = {"start": "connect_begin", "finish": "connect_finish"}.get(action, f"connect_{action}")
        reply = await self.holder_call(op, provider=provider, **fields)
        if reply.get("ok") is False:
            self.set_status(400)
        self.finish(json.dumps(reply))
