"""Logging for the router's handlers: never a query string or raw request text."""

from __future__ import annotations

import traceback

from tornado import web
from tornado.log import app_log, gen_log


class PathOnlyLogs:
    """Tornado names a request in its error logs by the full URI (and the
    request's repr), which would put OAuth codes and state, or a token in the
    URL, in the router's log: the path only, as in the access log."""

    def _request_summary(self) -> str:
        return f"{self.request.method} {self.request.path} ({self.request.remote_ip})"

    def log_exception(self, typ, value, tb):
        if isinstance(value, web.HTTPError):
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
