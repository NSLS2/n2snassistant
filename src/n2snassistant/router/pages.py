"""The router's own pages (the landing page, the connections page, sign-in
messages, errors): one HTML template with three markers, `%%TITLE%%`,
`%%BODY%%` and `%%SCRIPT%%`. A site replaces the plain built-in one with its
own file (`--page-template`) and serves the files it needs (`--static-dir`, at
`/_assistant/static/`). The markup of the bodies uses the class names of the
BNL web template (`button`, `boxed`, `sidebar`) plus `panel`, `actions` and
`status`, which the built-in template styles and a site template may style."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from tornado import web
from tornado.escape import xhtml_escape

from .logs import PathOnlyLogs

# The waiting page: the assistant's icon (the NSLS-II turtle, the storage ring)
# with a bunch going round the ring, twinkling AI sparkles inside it, a status
# line and a quote. The geometry is measured on the 512 px icon: ring centre
# and the middle of its band.
CX, CY, RING = 255.0, 258.5, 141.0
LIME, TEAL = "#B2D33B", "#105C78"
QUOTES = [
    "Injecting electrons into the storage ring…",
    "Aligning the undulators of your imagination…",
    "Asking Slurm nicely. Slurm is thinking about it.",
    "Rehearsing apologies for future bugs…",
    "Don't panic. It's mostly harmless.",
]


def _point(angle: float) -> tuple[float, float]:
    a = math.radians(angle)
    return CX + RING * math.sin(a), CY - RING * math.cos(a)


def _tail() -> str:
    """The bunch's tail: 16 arcs behind the head, fading out."""
    arcs = []
    for k in range(16):
        (x1, y1), (x2, y2) = _point(-(k + 1) * 3.2), _point(-k * 3.2)
        arcs.append(
            f'<path d="M{x1:.1f} {y1:.1f}A{RING:.0f} {RING:.0f} 0 0 1 {x2:.1f} {y2:.1f}" '
            f'opacity="{0.95 - k * 0.058:.2f}"/>'
        )
    return "".join(arcs)


def _sparkle(x: float, y: float, r: float, name: str) -> str:
    k = 0.13 * r
    d = (
        f"M{x} {y - r}Q{x + k:.1f} {y - k:.1f} {x + r} {y}Q{x + k:.1f} {y + k:.1f} {x} {y + r}"
        f"Q{x - k:.1f} {y + k:.1f} {x - r} {y}Q{x - k:.1f} {y - k:.1f} {x} {y - r}Z"
    )
    return f'<path class="spark {name}" d="{d}" fill="{TEAL}"/>'


_head_x, _head_y = _point(0)
STARTING_BODY = (
    '<div class="starting"><div class="turtle">'
    '<img src="/icons/prod/web-app-manifest-512x512.png" alt="" width="512" height="512">'
    '<svg viewBox="0 0 512 512" aria-hidden="true"><g class="orbit">'
    f'<g fill="none" stroke="{LIME}" stroke-width="28">{_tail()}</g>'
    f'<circle cx="{_head_x:.1f}" cy="{_head_y:.1f}" r="14" fill="{LIME}"/></g>'
    f"{_sparkle(316, 218, 38, 'a')}{_sparkle(352, 268, 17, 'b')}"
    '<rect class="cursor" x="251" y="297" width="102" height="36" rx="18" fill="#fff"/>'
    "</svg></div>"
    '<p class="status" role="status" aria-live="polite">'
    "<strong>Your assistant is starting on the cluster.</strong><br>"
    '<span id="msg">Waiting for a place on the cluster…</span></p>'
    '<p class="quote" id="quote" aria-hidden="true"></p></div>'
)

STARTING_CSS = f"""
.starting {{ max-width: 34em; margin: 0 auto 1.5em; padding: 1.5em 1em 1em; text-align: center;
  background: #fff; border: 1px solid #ccc; }}
.turtle {{ position: relative; width: 112px; height: 112px; margin: 0 auto 1em; }}
.turtle img, .turtle svg {{ position: absolute; inset: 0; width: 100%; height: 100%; }}
.orbit {{ transform-box: view-box; transform-origin: {CX}px {CY}px;
  animation: lap 1.5s linear infinite; }}
@keyframes lap {{ to {{ transform: rotate(360deg); }} }}
.cursor {{ opacity: 0; animation: blink 1.2s steps(1) infinite; }}
@keyframes blink {{ 0% {{ opacity: 0; }} 55% {{ opacity: 1; }} }}
.spark {{ transform-box: fill-box; transform-origin: center;
  animation: twinkle 2.4s ease-in-out infinite; }}
.spark.b {{ animation-delay: 1.2s; }}
@keyframes twinkle {{ 0%, 100% {{ transform: scale(.8); opacity: .65; }}
  50% {{ transform: scale(1.08); opacity: 1; }} }}
.starting .status {{ margin: 0 0 .8em; }}
.quote {{ min-height: 1.6em; margin: 0; color: #636667; font-style: italic; font-size: 90%;
  transition: opacity .6s; }}
.quote.out {{ opacity: 0; }}
@media (prefers-reduced-motion: reduce) {{
  .orbit, .cursor, .spark {{ animation: none; }}
  .turtle svg {{ animation: pulse 2.4s ease-in-out infinite; }}
  .quote {{ transition: none; }}
}}
@keyframes pulse {{ 50% {{ opacity: .45; }} }}
"""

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
.project form { display: flex; gap: .6em; align-items: center; margin: .2em 0; }
.project select { flex: 0 1 22em; min-width: 0; padding: .4em .5em; font: inherit;
                  background: #fff; border: 1px solid #c0c0c0; }
.project .button { margin: 0; padding: .4em 1em; }
.project small { display: block; margin-top: .3em; color: #636667; }
</style></head>
<body><h1>%%TITLE%%</h1>%%BODY%%%%SCRIPT%%</body></html>
""".replace("</style>", STARTING_CSS + "</style>")

MARKERS = re.compile(r"%%(TITLE|BODY|SCRIPT)%%")


def render(template: str, title: str, body: str, script: str = "") -> str:
    # One pass, so a marker inside the body or title is not replaced again.
    values = {"TITLE": xhtml_escape(title), "BODY": body, "SCRIPT": script}
    return MARKERS.sub(lambda m: values[m.group(1)], template)


class StaticFiles(PathOnlyLogs, web.StaticFileHandler):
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
        f'<div class="actions">{button("Sign in", "/_assistant/signin", "reversed")}</div>'
    )


def project_row(project: dict) -> str:
    if "profile" not in project:
        # A server started before profiles (0.0.20 and older) reports directories.
        return (
            f'<div class="project">{xhtml_escape(project["path"])}'
            "<small>Stop and start your server on the Server page to use profiles.</small></div>"
        )
    path = project["path"]
    choices = project.get("choices") or []
    usable = {c["name"]: c for c in choices if not c["refused"]}
    # A server from 0.0.25 on also offers its default directory, as "default".
    default_path = project.get("default_path")
    if default_path:
        usable["default"] = {"path": default_path}
    current = project["profile"] or ("default" if default_path else "")
    mine = usable.get(current, {})
    notes = "".join(
        f"<small>{xhtml_escape(text)}</small>"
        for text in [
            *(
                f"{what}: {', '.join(mine[key])}"
                for key, what in (
                    ("ro", "Also mounted read-only"),
                    ("rw", "Also mounted read-write"),
                    ("publish", "Ports published from the sandbox"),
                    ("host_port", "Ports of this node opened into the sandbox"),
                )
                if mine.get(key)
            ),
            project.get("note"),
            *(f"Profile {c['name']} was refused: {c['refused']}" for c in choices if c["refused"]),
            "Add profiles in ~/.config/n2snassistant.json." if list(usable) == ["default"] else "",
        ]
        if text
    )
    if not default_path and not any(name != current for name in usable):
        here = f"{current} ({path})" if current else path
        return f'<div class="project">{xhtml_escape(here)}{notes}</div>'
    offered = {**({current: {"path": path}} if current and current not in usable else {}), **usable}
    options = "".join(
        f'<option value="{xhtml_escape(name)}"{" selected" if name == current else ""}>'
        f"{xhtml_escape(name)} ({xhtml_escape(c['path'])})</option>"
        for name, c in offered.items()
    )
    return (
        '<div class="project"><form method="post" action="/_assistant/project">'
        f'<select name="profile">{options}</select>'
        '<button class="button">Switch</button></form>'
        f"<small>Switching stops OpenCode, and anything it is running.</small>{notes}</div>"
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
        rows.append(("Profile", project_row(project)))
    table = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in rows)
    buttons = button("Open the assistant", "/_assistant/open", "reversed")
    if providers:
        buttons += button("Connections", "/_assistant/connections")
    buttons += button("Server", "/_assistant/server")
    buttons += button("Sign out", "/_assistant/logout", "alt2")
    return (
        f"<p>Signed in to JupyterHub as <strong>{xhtml_escape(name)}</strong>.</p>"
        f'<table class="status">{table}</table><div class="actions">{buttons}</div>'
        '<p><small><a href="/_assistant/hub">JupyterHub</a></small></p>'
    )


EASTERN = ZoneInfo("America/New_York")


def when(iso: str | None, now: datetime) -> str:
    """A Hub time as "12 min ago (2026-12-09 10:22 EST)"."""
    if not iso:
        return "—"
    t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    minutes = max(0, int((now - t).total_seconds() // 60))
    if minutes < 1:
        ago = "just now"
    elif minutes < 60:
        ago = f"{minutes} min ago"
    elif minutes < 48 * 60:
        ago = f"{minutes // 60} h {minutes % 60} min ago"
    else:
        ago = f"{minutes // (24 * 60)} days ago"
    return f"{ago} ({t.astimezone(EASTERN):%Y-%m-%d %H:%M %Z})"


def action(name: str, label: str, kind: str = "", confirm: str = "") -> str:
    check = f" onsubmit=\"return confirm('{confirm}')\"" if confirm else ""
    return (
        f'<form method="post" action="/_assistant/server"{check}>'
        f'<input type="hidden" name="action" value="{name}">'
        f'<button class="button {kind}">{label}</button></form>'
    )


def server_page(state: str, server: dict, now: datetime | None = None) -> str:
    """The user's assistant server: its state and Start, Stop and Delete."""
    now = now or datetime.now(UTC)
    delete = action(
        "delete",
        "Delete",
        "alt2",
        "Delete your assistant server? Anything OpenCode is running stops.",
    )
    if state == "running":
        shown, actions = "Running", action("stop", "Stop") + delete
    elif state == "pending:stop":
        shown, actions = "Stopping", ""
    elif state.startswith("pending"):
        shown, actions = "Starting", action("stop", "Stop")
    elif server:
        shown, actions = "Stopped", action("start", "Start", "reversed") + delete
    else:
        shown, actions = "No server", action("start", "Start", "reversed")
    rows = [("State", shown)]
    if server:
        rows += [
            ("Started", when(server.get("started"), now)),
            ("Last activity", when(server.get("last_activity"), now)),
        ]
    table = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in rows)
    starting = STARTING_BODY if state == "pending:spawn" else ""
    return (
        f'{starting}<table class="status">{table}</table>'
        f'<div class="actions">{actions}{button("Back", "/", "alt2")}</div>'
        "<ul><li><strong>Start</strong> starts your assistant server on the cluster; "
        "it starts by itself too when you open the assistant.</li>"
        "<li><strong>Stop</strong> ends the server's job. Your files and profiles stay; "
        "anything OpenCode was running stops. To restart it, press Stop, then "
        "<strong>Open the assistant</strong>.</li>"
        "<li><strong>Delete</strong> stops it and also removes JupyterHub's record of it, "
        "so the next Start is a new server.</li></ul>"
    )
