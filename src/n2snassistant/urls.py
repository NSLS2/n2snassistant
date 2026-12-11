"""Request and response filters shared by the router and the server extension."""

from __future__ import annotations

import urllib.parse


def without_token(query: str) -> str:
    """`query` without its `token` parameters. JupyterHub and Jupyter accept a
    token in the URL (?token=...); it is checked before a request is proxied
    and must not travel on to OpenCode, where the sandbox could read it."""
    if not query:
        return query
    kept = [
        part
        for part in query.split("&")
        if urllib.parse.unquote_plus(part.partition("=")[0]).strip().lower() != "token"
    ]
    return "&".join(kept)


def without_token_url(url: str) -> str:
    """`url` (a Referer) without the `token` parameters of its query."""
    base, sep, rest = url.partition("?")
    if not sep:
        return url
    query, hash_, fragment = rest.partition("#")
    query = without_token(query)
    return base + ("?" + query if query else "") + hash_ + fragment


# Response headers from OpenCode (that is, from the sandbox) that act on the
# whole host name or beyond, never only on the page that carries them: cookies,
# clearing the site's cookies and storage, browser reports (which would send
# later URLs, OAuth callbacks included, elsewhere, or POST to the router's
# controls), and a service worker scope wider than its own path.
DROPPED_RESPONSE_HEADERS = {
    "set-cookie",
    "clear-site-data",
    "nel",
    "report-to",
    "reporting-endpoints",
    "service-worker-allowed",
    "content-security-policy-report-only",
}


def response_header(name: str, value):
    """The value to pass on for an upstream response header, None to drop it.
    A Content-Security-Policy keeps everything but its report directives."""
    lower = name.lower()
    if lower in DROPPED_RESPONSE_HEADERS:
        return None
    if lower == "content-security-policy" and isinstance(value, str):
        # One header can hold several policies, separated by commas.
        policies = []
        for policy in value.split(","):
            kept = [
                d.strip()
                for d in policy.split(";")
                if d.strip() and d.split()[0].lower() not in ("report-uri", "report-to")
            ]
            if kept:
                policies.append("; ".join(kept))
        return ", ".join(policies) or None
    return value
