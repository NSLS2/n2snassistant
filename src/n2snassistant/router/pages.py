"""The router's own pages (the landing page, the connections page, sign-in
messages, errors): one HTML template with three markers, `%%TITLE%%`,
`%%BODY%%` and `%%SCRIPT%%`. A site replaces the plain built-in one with its
own file (`--page-template`) and serves the files it needs (`--static-dir`, at
`/_assistant/static/`). The markup of the bodies uses the class names of the
BNL web template (`button`, `boxed`, `sidebar`) plus `panel`, `actions` and
`status`, which the built-in template styles and a site template may style."""

from __future__ import annotations

import re

from tornado import web
from tornado.escape import xhtml_escape

DEFAULT_TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>%%TITLE%%</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="/icons/prod/favicon.ico" sizes="any">
<link rel="icon" type="image/png" href="/icons/prod/favicon-96x96.png">
<link rel="apple-touch-icon" href="/icons/prod/apple-touch-icon.png">
<style>
body { font-family: system-ui, sans-serif; max-width: 44em; margin: 3em auto;
       padding: 0 1em; color: #333; line-height: 1.5; }
h1 { border-bottom: 1px solid #105c78; }
a { color: #105c78; }
code { background: #f3f3f3; padding: 0 .3em; }
.button { display: inline-block; padding: .4em 1em; margin: 0 .5em .5em 0;
          border: 1px solid #25728d; background: #fff; color: #25728d; font: inherit;
          font-weight: 600; text-decoration: none; cursor: pointer; }
.button:hover, .button.reversed { background: #25728d; color: #fff; }
.button.reversed:hover { background: #fff; color: #25728d; }
.button.alt2 { border-color: #858889; color: #858889; }
.button.alt2:hover { background: #858889; color: #fff; }
.boxed { padding: .1em 1em; margin-bottom: 1.5em; border: 1px solid #c0c0c0; }
.boxed.alt1 { border-color: #769e2d; }
.boxed.alt3 { border-color: #00addc; }
.boxed.warn { border-color: #fc6; background: #ffc; }
.panel { padding: .1em 1em; margin-bottom: 1.5em; background: #f2f5f7; border: 1px solid #ddd; }
.actions form { display: inline; }
table.status { border-collapse: collapse; margin-bottom: 1.5em; }
table.status th, table.status td { border: 1px solid #c0c0c0; padding: .15em .6em;
                                   text-align: left; }
table.status th { background: #eaeaea; }
</style></head>
<body><h1>%%TITLE%%</h1>%%BODY%%%%SCRIPT%%</body></html>
"""

MARKERS = re.compile(r"%%(TITLE|BODY|SCRIPT)%%")


def render(template: str, title: str, body: str, script: str = "") -> str:
    # One pass, so a marker inside the body or title is not replaced again.
    values = {"TITLE": xhtml_escape(title), "BODY": body, "SCRIPT": script}
    return MARKERS.sub(lambda m: values[m.group(1)], template)


class StaticFiles(web.StaticFileHandler):
    """The site's files for its template: public (browsers fetch CSS and fonts
    without cookies), and cached for an hour."""

    def set_extra_headers(self, path):
        self.set_header("Cache-Control", "public, max-age=3600")


def button(label: str, href: str, kind: str = "") -> str:
    return f'<a class="button {kind}" href="{href}">{label}</a>'


STATE_TEXT = {
    "running": "Running",
    "stopped": "Stopped; it starts when you open the assistant",
}


def landing_public(providers: dict) -> str:
    names = [xhtml_escape(p.title) for p in providers.values()]
    titles = " and ".join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names)
    optional = (
        f"<li>Optional, read-only connections to your own {titles}, which you "
        "switch on and off yourself.</li>"
        if providers
        else ""
    )
    return (
        "<p>OpenCode, an AI coding assistant, in your browser. It runs in a sandbox on the "
        "NSLS-II cluster, as your own user.</p>"
        "<ul><li>You sign in with your BNL account through JupyterHub, then with Microsoft "
        "Entra ID for the AI gateway.</li>"
        f"{optional}"
        "<li>Access is limited to the groups and people NSLS-II has enabled. Its use "
        "follows the NSLS-II AI Coding Assistant Policy.</li></ul>"
        f'<div class="actions">{button("Sign in", "/_assistant/open", "reversed")}</div>'
    )


def project_row(project: dict) -> str:
    current = project["path"]
    choices = project.get("choices") or []
    usable = [c["path"] for c in choices if not c["refused"]]
    offered = usable if current in usable else [current, *usable]
    notes = "".join(
        f"<br><small>{xhtml_escape(text)}</small>"
        for text in [
            project.get("note"),
            *(f"{c['path']} was refused: {c['refused']}" for c in choices if c["refused"]),
        ]
        if text
    )
    if len(offered) < 2:
        return xhtml_escape(current) + notes
    options = "".join(
        f"<option{' selected' if p == current else ''}>{xhtml_escape(p)}</option>" for p in offered
    )
    return (
        '<form method="post" action="/_assistant/project">'
        f'<select name="path">{options}</select> '
        '<button class="button">Switch</button></form>'
        f"<br><small>Switching stops OpenCode, and anything it is running.</small>{notes}"
    )


def landing_user(name: str, state: str, status: dict, providers: dict) -> str:
    rows = [("Server", STATE_TEXT.get(state, "Starting"))]
    if state == "running":
        if status.get("signin_required"):
            account = (status.get("account") or {}).get("username") or status.get("account")
            rows.append(
                (
                    "Assistant sign-in",
                    f"Signed in as {xhtml_escape(str(account))}"
                    if status.get("signed_in")
                    else "Not signed in yet; it asks when you open the assistant",
                )
            )
    project = status.get("project_dir")
    if project:
        rows.append(("Project directory", project_row(project)))
    table = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in rows)
    buttons = button("Open the assistant", "/_assistant/open", "reversed")
    if providers:
        buttons += button("Connections", "/_assistant/connections")
    buttons += button("JupyterHub", "/_assistant/hub")
    buttons += button("Sign out", "/_assistant/logout", "alt2")
    return (
        f"<p>Signed in to JupyterHub as <strong>{xhtml_escape(name)}</strong>.</p>"
        f'<table class="status">{table}</table><div class="actions">{buttons}</div>'
    )
