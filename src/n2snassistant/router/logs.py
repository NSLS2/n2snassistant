"""Logging for the router's handlers: never a query string or raw request text."""

from __future__ import annotations

import time
import traceback

from tornado import web
from tornado.log import app_log, gen_log

REPEAT_SECONDS = 60.0
_denied: dict[tuple[str, str], float] = {}


def repeated_denial(request) -> bool:
    """True when a denied request (401 or 403) repeats one from the same client
    address for the same path less than a minute ago: it is not logged again.
    A stale browser tab asks for the event stream about once a second, and each
    refusal was two log lines. Decided once per request, so the access log and
    the exception log agree."""
    if not hasattr(request, "_repeated_denial"):
        now = time.monotonic()
        key = (request.remote_ip, request.path)
        last = _denied.get(key)
        request._repeated_denial = last is not None and now - last < REPEAT_SECONDS
        if not request._repeated_denial:
            _denied[key] = now
        if len(_denied) > 1024:
            for k in [k for k, v in _denied.items() if now - v >= REPEAT_SECONDS]:
                del _denied[k]
    return request._repeated_denial


class PathOnlyLogs:
    """Tornado names a request in its error logs by the full URI (and the
    request's repr), which would put OAuth codes and state, or a token in the
    URL, in the router's log: the path only, as in the access log."""

    def _request_summary(self) -> str:
        return f"{self.request.method} {self.request.path} ({self.request.remote_ip})"

    def log_exception(self, typ, value, tb):
        if isinstance(value, web.HTTPError):
            if value.status_code in (401, 403) and repeated_denial(self.request):
                return
            # The message can hold text from the request (an OAuth
            # error_description): repr, so it cannot forge log lines.
            if value.log_message:
                message = value.log_message % value.args if value.args else value.log_message
                gen_log.warning("%d %s: %r", value.status_code, self._request_summary(), message)
            return
        # The traceback's frames, and the message as repr (it can hold text
        # from a user's server), so no line of it can be forged.
        app_log.error(
            "Uncaught exception %s: %s %r\n%s",
            self._request_summary(),
            typ.__name__,
            str(value),
            "".join(traceback.format_tb(tb)),
        )
