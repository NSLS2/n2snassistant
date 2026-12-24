"""The router's own pages (the landing page, the connections page, sign-in
messages, errors): one HTML template with three markers, `%%TITLE%%`,
`%%BODY%%` and `%%SCRIPT%%`. A site replaces the plain built-in one with its
own file (`--page-template`) and serves the files it needs (`--static-dir`, at
`/_assistant/static/`). The markup of the bodies uses the class names of the
BNL web template (`button`, `boxed`, `sidebar`) plus `panel`, `actions` and
`status`, which the built-in template styles and a site template may style."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from tornado import web
from tornado.escape import xhtml_escape

from .logs import PathOnlyLogs

# The waiting page while the cluster starts the user's server: the assistant's
# icon, the steps with the one under way, and a light-hearted line that changes
# now and then. Nothing moves; the page script only updates the text.
QUOTES = [
    "Injecting electrons into the storage ring…",
    "Aligning the undulators…",
    "Asking Slurm nicely. Slurm is considering it.",
    "Topping up the beam current…",
    "Checking the beam is stable before opening the shutter…",
    "Rehearsing apologies for future bugs…",
    "Calibrating the sense of humour. Results inconclusive.",
    "Don't panic. It's mostly harmless.",
]
# The Hub reports one state for the whole start (queued at Slurm and starting
# up alike), then "running": a step for each.
STEPS = [
    ("start", "Starting the OpenCode server on the cluster"),
    ("open", "Opening the assistant"),
]
NOW = ' class="now" aria-current="step"'
STARTING_BODY = (
    '<div class="starting">'
    '<img class="starting-icon" src="/icons/prod/web-app-manifest-192x192.png" alt="" '
    'width="64" height="64">'
    '<p class="status" role="status" aria-live="polite">'
    "<strong>OpenCode is starting on the cluster.</strong><br>"
    '<span id="msg">This usually takes under 30 seconds.</span>'
    "</p>"
    '<ol class="steps">'
    + "".join(
        f'<li id="step-{name}"{NOW if i == 0 else ""}>{text}</li>'
        for i, (name, text) in enumerate(STEPS)
    )
    + "</ol>"
    '<p class="quote" id="quote" aria-hidden="true"></p></div>'
)

STARTING_CSS = """
.starting { max-width: 34em; margin: 0 auto 1.5em; padding: 1.5em 1.5em 1em; text-align: center;
  background: #fff; border: 1px solid #ccc; }
.starting-icon { display: block; width: 64px; height: 64px; margin: 0 auto 1em; }
.starting .status { margin: 0 0 1em; }
.steps { display: inline-block; margin: 0 0 1em; padding-left: 1.6em; text-align: left; }
.steps li { margin: .2em 0; color: #636667; }
.steps li.now { color: inherit; font-weight: bold; }
.steps li.done { color: inherit; }
.steps li.done::marker { content: "✓  "; color: #105C78; }
.quote { min-height: 1.6em; margin: 0; color: #636667; font-style: italic; font-size: 90%; }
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
details.help { margin: 0 0 1.5em; }
details.help summary { cursor: pointer; color: #105c78; }
.codebox { position: relative; margin: 0 0 1em; }
.codebox pre { margin: 0; padding: .8em 3em .8em 1em; overflow-x: auto; color: #333;
               font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
               font-size: 90%; line-height: 1.5; background: #f6f8fa;
               border: 1px solid #d0d7de; border-radius: 6px; }
.codebox .copy-button { position: absolute; top: .4em; right: .4em; display: flex;
                        align-items: center; justify-content: center; width: 2em;
                        height: 2em; padding: 0; color: #636667; background: transparent;
                        border: 1px solid transparent; border-radius: 4px; cursor: pointer; }
.codebox .copy-button:hover, .codebox .copy-button:focus-visible {
  color: #105c78; background: #fff; border-color: #d0d7de; }
.codebox .copy-button svg { width: 1.1em; height: 1.1em; }
</style></head>
<body><h1>%%TITLE%%</h1>%%BODY%%%%SCRIPT%%</body></html>
""".replace("</style>", STARTING_CSS + "</style>")

# On every page: a form that starts (class "starts") or stops (class "stops") the
# server waits for the Hub to answer, a few seconds with the old page unchanged, so
# its button says what is happening. Without the script the form works as before.
START_FORM_SCRIPT = """
<script>
(function () {
  var forms = document.querySelectorAll('form.starts, form.stops');
  if (!forms.length) { return; }
  var note = document.createElement('p');
  note.className = 'start-note';
  note.setAttribute('role', 'status');
  note.setAttribute('aria-live', 'polite');
  var actions = forms[0].closest('.actions') || forms[0];
  actions.parentNode.insertBefore(note, actions.nextSibling);
  document.addEventListener('submit', function (e) {
    var form = e.target;
    var stops = form.classList.contains('stops');
    if (e.defaultPrevented || !(stops || form.classList.contains('starts'))) { return; }
    var b = form.querySelector('button');
    if (b) {
      b.setAttribute('data-label', b.textContent);
      b.disabled = true;
      b.textContent = stops ? 'Stopping OpenCode\u2026' : 'Starting OpenCode\u2026';
    }
    note.textContent = stops
      ? 'Stopping OpenCode; this takes a few seconds.'
      : 'Starting OpenCode; this takes a few seconds.';
  });
  // Back from the next page shows this one from the cache: the button again.
  window.addEventListener('pageshow', function (e) {
    if (!e.persisted) { return; }
    forms.forEach(function (form) {
      var b = form.querySelector('button');
      if (b && b.hasAttribute('data-label')) {
        b.textContent = b.getAttribute('data-label');
        b.disabled = false;
      }
    });
    note.textContent = '';
  });
})();
</script>
"""

# On every page: a copy icon in the corner of each code box (pre.copy). Added by
# the script, so a browser without the clipboard API shows no button that cannot work.
COPY_SCRIPT = """
<script>
(function () {
  if (!navigator.clipboard || !window.isSecureContext) { return; }
  var svg = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">';
  var icons = {
    Copy: svg + '<rect x="8" y="8" width="12" height="12" rx="2"/>' +
      '<path d="M16 4H6a2 2 0 0 0-2 2v10"/></svg>',
    Copied: svg + '<path d="M5 12l5 5 9-10"/></svg>',
    'Copy failed': svg + '<path d="M6 6l12 12M18 6L6 18"/></svg>'
  };
  function show(b, label) {
    b.innerHTML = icons[label];
    b.title = label;
    b.setAttribute('aria-label', label);
  }
  document.querySelectorAll('pre.copy').forEach(function (pre) {
    var b = document.createElement('button');
    b.type = 'button';
    b.className = 'copy-button';
    show(b, 'Copy');
    b.addEventListener('click', function () {
      navigator.clipboard.writeText(pre.textContent).then(function () {
        show(b, 'Copied');
      }, function () {
        show(b, 'Copy failed');
      });
      setTimeout(function () { show(b, 'Copy'); }, 2000);
    });
    pre.parentNode.insertBefore(b, pre);
  });
})();
</script>
"""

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


def landing_public() -> str:
    return (
        "<p>OpenCode, an AI coding assistant, in your browser.</p>"
        f'<div class="actions">{button("Sign in", "/_assistant/signin", "reversed")}</div>'
    )


def project_row(project: dict) -> str:
    if "profile" not in project:
        # A server started before profiles (0.0.20 and older) reports directories.
        return (
            f'<div class="project">{xhtml_escape(project["path"])}'
            "<small>Stop and start the OpenCode server on the Server page to use "
            "profiles.</small></div>"
        )
    path = project["path"]
    choices = project.get("choices") or []
    usable = {c["name"]: c for c in choices if not c["refused"]}
    # A server from 0.0.25 on also offers its default directory, as "default".
    default_path = project.get("default_path")
    if default_path:
        usable["default"] = {"path": default_path}
    current = project["profile"] or ("default" if default_path else "")
    notes = "".join(
        f"<small>{xhtml_escape(text)}</small>"
        for text in [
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


PROFILE_HELP = """<details class="help"><summary>How to add or change profiles</summary>
<p>A profile is the directory the assistant starts in, with any extra folders it may
read or write. List yours in <code>~/.config/n2snassistant.json</code>
(edit it with any editor, for example from a JupyterLab terminal, a VDI desktop or any
other console access to your home):</p>
<div class="codebox"><pre class="copy">{
  "default": "myproject1",
  "opencode": "latest",
  "profiles": {
    "myproject1": {"dir": "~/myproject1"},
    "myproject2": {
      "dir": "~/myproject2",
      "ro": ["~/myreadonlydir"],
      "rw": ["~/mywritabledir"]
    }
  }
}</pre></div>
<ul>
<li><code>dir</code>: the directory to start in, read-write. It must exist inside your home,
be given by its real path (not through a symlink) and not be in a dot-directory such as
<code>~/.config</code>. If it is in a git repository, the whole repository is mounted.
Without <code>dir</code> the profile starts in the site's default directory.</li>
<li><code>ro</code> and <code>rw</code>: extra paths mounted read-only or read-write. Each
must exist. List only what the assistant needs, never a whole data area.</li>
<li><code>default</code>: the profile listed first. A profile may not be called
<code>default</code>: that name is kept for the site's default directory.</li>
<li><code>opencode</code> (beside <code>profiles</code>, not inside one): the OpenCode
version to run, for every profile. <code>"latest"</code> is the newest build the site
offers; <code>"default"</code> (also what you get without this line) is the pinned version
installed in <code>/usr/local/bin</code>; or name another version the site offers. The
Server page shows the choice.</li>
</ul>
<p>To check the file after saving it, run:</p>
<div class="codebox"><pre class="copy">python3 -m json.tool ~/.config/n2snassistant.json \
&gt; /dev/null &amp;&amp; echo "valid JSON"</pre></div>
<p>This prints &ldquo;valid JSON&rdquo;, or the line and column of the first mistake (a
missing comma or quote, or a comma after the last item). Reloading this page then checks
each profile and shows any that is refused, with the reason. Switching stops OpenCode and
anything it is running.</p>
</details>"""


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
    # A server from before profiles (0.0.20 and older) has no "profile" to explain.
    profile_help = PROFILE_HELP if project and "profile" in project else ""
    if state == "stopped":
        # Starting the server is the user's own same-origin POST, never a page load.
        buttons = (
            '<form class="starts" method="post" action="/_assistant/signin">'
            '<input type="hidden" name="next" value="/">'
            '<button class="button reversed">Open the assistant</button></form>'
        )
    else:
        buttons = button("Open the assistant", "/_assistant/open", "reversed")
    if providers:
        buttons += button("Connections", "/_assistant/connections")
    buttons += button("Server", "/_assistant/server")
    buttons += button("JupyterHub", "/_assistant/hub")
    buttons += button("Sign out", "/_assistant/logout", "alt2")
    return (
        f"<p>Signed in to JupyterHub as <strong>{xhtml_escape(name)}</strong>.</p>"
        f'<table class="status">{table}</table>{profile_help}'
        f'<div class="actions">{buttons}</div>'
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
    kind_class = {"start": "starts", "stop": "stops", "delete": "stops"}.get(name)
    starts = f' class="{kind_class}"' if kind_class else ""
    return (
        f'<form{starts} method="post" action="/_assistant/server"{check}>'
        f'<input type="hidden" name="action" value="{name}">'
        f'<button class="button {kind}">{label}</button></form>'
    )


def choice_text(opencode: dict) -> str:
    """The OpenCode version the user chose in their settings file (a server
    from 0.2.5 on reports it): the one the running sandbox started with, the
    one the next start takes when the file has changed since, and why the
    file's choice is refused."""
    started, coming = opencode.get("choice"), opencode.get("next_choice") or ""
    text = xhtml_escape(str((started if started is not None else coming) or "site default"))
    if started is not None and started != coming:
        text += (
            f"<br><small>From the next start: {xhtml_escape(str(coming or 'site default'))}</small>"
        )
    if opencode.get("next_note"):
        text += f"<br><small>{xhtml_escape(str(opencode['next_note']))}</small>"
    return text


CHOICE_HELP = (
    "<li><strong>OpenCode choice</strong> is the OpenCode version you run. To run another "
    'version that this site offers, add <code>"opencode": "VERSION"</code> to '
    "<code>~/.config/n2snassistant.json</code>. It applies the next time OpenCode starts: "
    "after a profile switch, or after Stop and Start here. A newer version updates "
    "OpenCode's session database, so going back to an older one may not work.</li>"
)


def server_page(
    state: str,
    server: dict,
    now: datetime | None = None,
    versions=(),
    touch_bar: str = "",
    opencode: dict | None = None,
) -> str:
    """The user's assistant server: its state and Start, Stop and Delete, the
    `versions` (name, version or None) that are known, the user's choice of
    OpenCode version (`opencode`, the server's status), and links that set the
    touch bar for this browser (`touch_bar` + hide, show or auto)."""
    now = now or datetime.now(UTC)
    delete = action(
        "delete",
        "Delete",
        "alt2",
        "Delete the OpenCode server? Anything OpenCode is running stops.",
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
    rows += [
        (name, xhtml_escape(v) if isinstance(v, str) and v else "unknown") for name, v in versions
    ]
    chosen = isinstance(opencode, dict) and "next_choice" in opencode
    if chosen:
        rows.append(("OpenCode choice", choice_text(opencode)))
    table = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in rows)
    starting = STARTING_BODY if state == "pending:spawn" else ""
    return (
        f'{starting}<table class="status">{table}</table>'
        f'<div class="actions">{actions}{button("Back", "/", "alt2")}</div>'
        "<ul><li><strong>Start</strong> starts the OpenCode server on the cluster; "
        "it starts by itself too when you open the assistant.</li>"
        "<li><strong>Stop</strong> ends the server's job. Your files and profiles stay; "
        "anything OpenCode was running stops. To restart it, press Stop, then "
        "<strong>Open the assistant</strong>.</li>"
        "<li><strong>Delete</strong> stops it and also removes JupyterHub's record of it, "
        "so the next Start is a new server.</li>"
        + (CHOICE_HELP if chosen else "")
        + "</ul>"
        + (touch_bar_choice(touch_bar) if touch_bar else "")
    )


def touch_bar_choice(base: str) -> str:
    links = " ".join(
        button(label, xhtml_escape(base + value), "alt2")
        for label, value in (("Hide", "hide"), ("Show", "show"), ("Automatic", "auto"))
    )
    return (
        "<h2>Touch bar</h2>"
        "<p>OpenCode shows a touch bar (<strong>+ / @ !</strong> and <strong>Send</strong>, "
        "Enter adds a new line) when the browser says it is a touch-only device; a laptop "
        "can say so after it was used as a tablet. Choose for this browser (and an "
        "assistant app installed from it); it opens the assistant with the choice:</p>"
        f'<div class="actions">{links}</div>'
    )
