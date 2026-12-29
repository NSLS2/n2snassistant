"""The router's own pages (the landing page, the connections page, sign-in
messages, errors): one HTML template with three markers, `%%TITLE%%`,
`%%BODY%%` and `%%SCRIPT%%`. A site replaces the plain built-in one with its
own file (`--page-template`) and serves the files it needs (`--static-dir`, at
`/_assistant/static/`). The markup of the bodies uses the class names of the
BNL web template (`button`, `boxed`, `sidebar`) plus `panel`, `actions` and
`status`, which the built-in template styles and a site template may style.

The same pages are also served under `/_assistant/app/` in APP_TEMPLATE, which
a site cannot replace: a compact page for the installed app window, in the
light or dark scheme."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from urllib.parse import quote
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
table.status td { overflow-wrap: anywhere; }
@media (max-width: 36em) {
  table.status, table.status tbody, table.status tr { display: block; }
  table.status th, table.status td { display: block; width: auto; }
  table.status th { border-bottom: 0; }
}
.project form { display: flex; flex-wrap: wrap; gap: .6em; align-items: center;
  margin: .2em 0; }
.project select { flex: 1 1 12em; max-width: 22em; min-width: 0; padding: .4em .5em; font: inherit;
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

MARKERS = re.compile(r"%%(TITLE|BODY|SCRIPT|NAV|SCHEME|THEME)%%")
# An opening tag, up to its closing ">" (a ">" inside a quoted attribute does not close it).
START_TAGS = [
    re.compile(rf"<{name}(?=[\s/>])(?:[^>\"']|\"[^\"]*\"|'[^']*')*>", re.IGNORECASE)
    for name in ("head", "body")
]
DOCTYPE = re.compile(r"\s*<!doctype[^>]*>", re.IGNORECASE)
# Text a tag in it is not a tag of the page: comments, scripts and styles.
INERT = re.compile(r"<!--.*?-->|<(script|style)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)


def early_position(template: str) -> int:
    """Where a script goes to run before any of the page can be painted: after the
    <head> tag, else the <body> tag, else the doctype (a script before it would
    put the browser in quirks mode), else the start of the document. A tag inside
    a comment, script or style is not one."""
    inert = [m.span() for m in INERT.finditer(template)]
    for tag in START_TAGS:
        for found in tag.finditer(template):
            if not any(start <= found.start() < end for start, end in inert):
                return found.end()
    found = DOCTYPE.match(template)
    return found.end() if found else 0


def render(
    template: str,
    title: str,
    body: str,
    script: str = "",
    nav: str = "",
    scheme: str = "",
    early: str = "",
) -> str:
    # `early` runs before any of the page can be painted.
    if early:
        at = early_position(template)
        template = template[:at] + early + template[at:]
    # One pass, so a marker inside the body or title is not replaced again.
    values = {
        "TITLE": xhtml_escape(title),
        "BODY": body,
        "SCRIPT": script,
        "NAV": nav,
        "SCHEME": f' data-scheme="{scheme}"' if scheme else "",
        "THEME": theme_meta(scheme),
    }
    return MARKERS.sub(lambda m: values[m.group(1)], template)


# -- The app pages -----------------------------------------------------------

APP_PREFIX = "/_assistant/app"
SCHEMES = ("light", "dark")
# The window's title bar and the page's bar share a colour in each scheme.
BAR = {"light": "#105c78", "dark": "#0b2e3b"}
# The links and form actions that have an app version (a page under APP_PREFIX
# keeps the user there), and the pages that move to it in the app window.
APP_LINKS = re.compile(
    r"/_assistant/(server|connections|project|[a-z0-9]+/(?:connect|renew|disconnect))"
)
LINK_ATTRIBUTE = re.compile(r"""(href|action)=(["'])(/[^"']*)\2""")
APP_PAGES = {
    "/": APP_PREFIX + "/",
    "/_assistant/server": APP_PREFIX + "/server",
    "/_assistant/connections": APP_PREFIX + "/connections",
}

APP_DARK = (
    "--bg:#11181c;--surface:#1a2329;--text:#e4ebee;--muted:#9aa9b1;--border:#2e3b43;"
    "--link:#6cc4e0;--accent:#6cc4e0;--accent-text:#0b2e3b;--code:#243139;"
    "--warn-bg:#3a3217;--warn-border:#8a6d1f;--field:#11181c;color-scheme:dark;"
)

# The brand icons of the connection panels (the classes of Font Awesome, which only
# a site template loads), drawn as masks so they take the text colour.
BRAND_ICONS = {
    "github": (
        "0 0 16 16",
        '<path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 '
        "0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15"
        "-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07"
        "-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 "
        "2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 "
        "1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 "
        '1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0016 8c0-4.42-3.58-8-8-8z"/>',
    ),
    "slack": (
        "0 0 24 24",
        '<rect x="8.5" y="2" width="3.5" height="8.5" rx="1.75"/>'
        '<rect x="13.5" y="8.5" width="8.5" height="3.5" rx="1.75"/>'
        '<rect x="12" y="13.5" width="3.5" height="8.5" rx="1.75"/>'
        '<rect x="2" y="12" width="8.5" height="3.5" rx="1.75"/>',
    ),
    "jira": (
        "0 0 24 24",
        '<path fill-rule="evenodd" d="M12 2l10 10-10 10L2 12zM12 7.5L16.5 12 12 16.5 7.5 12z"/>',
    ),
    "microsoft": (
        "0 0 24 24",
        '<path d="M2 2h9.5v9.5H2zM12.5 2H22v9.5h-9.5zM2 12.5h9.5V22H2zM12.5 12.5H22V22h-9.5z"/>',
    ),
}


def brand_icon_css() -> str:
    rules = [
        ".fab { display: inline-block; width: 1em; height: 1em; vertical-align: -.12em;"
        " background: currentColor; -webkit-mask: var(--icon) center / contain no-repeat;"
        " mask: var(--icon) center / contain no-repeat; }"
    ]
    for name, (box, shapes) in BRAND_ICONS.items():
        svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{box}">{shapes}</svg>'
        rules.append(f'.fa-{name} {{ --icon: url("data:image/svg+xml,{quote(svg)}"); }}')
    return "\n".join(rules) + "\n"


APP_CSS = (
    """
:root { --bg:#f3f6f7; --surface:#fff; --text:#1d2b32; --muted:#5b6b73; --border:#d3dce0;
  --link:#105c78; --accent:#25728d; --accent-text:#fff; --code:#e9eef0;
  --warn-bg:#fff7d6; --warn-border:#e3c04a; --field:#fff; --bar:%LIGHT_BAR%;
  color-scheme: light; }
:root[data-scheme="dark"] { %DARK% --bar:%DARK_BAR%; }
@media (prefers-color-scheme: dark) {
  :root:not([data-scheme]) { %DARK% --bar:%DARK_BAR%; } }
body { margin: 0; background: var(--bg); color: var(--text);
  font: 16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
.bar { position: sticky; top: 0; z-index: 1; display: flex; align-items: center; gap: .6em;
  padding: .4em 1em; background: var(--bar); color: #fff; }
.bar img { width: 28px; height: 28px; border-radius: 6px; }
.bar nav { display: flex; gap: .2em; margin-left: auto; }
.bar nav a { padding: .2em .8em; color: #fff; text-decoration: none; opacity: .85;
  border-radius: 999px; }
.bar nav a[aria-current] { background: rgba(255,255,255,.2); opacity: 1; }
@media (max-width: 32em) { .bar strong { display: none; } .bar nav a { padding: .2em .6em; } }
main { max-width: 46em; margin: 0 auto; padding: .5em 1em 3em; }
main:has(.panels) { max-width: 70em; }
h1 { margin: .7em 0 .5em; font-size: 1.5em; }
h3 { margin: 0 0 .4em; }
a { color: var(--link); }
code { padding: 0 .3em; background: var(--code); border-radius: 4px; }
.button { display: inline-block; padding: .4em 1em; margin: 0; color: var(--accent);
  font: inherit; font-weight: 600; text-decoration: none; cursor: pointer;
  background: transparent; border: 1px solid var(--accent); border-radius: 8px; }
.button:hover, .button.reversed { color: var(--accent-text); background: var(--accent); }
.button.reversed:hover { color: var(--accent); background: transparent; }
.button.alt2 { color: var(--muted); border-color: var(--muted); }
.button.alt2:hover { color: var(--bg); background: var(--muted); }
.button:disabled { opacity: .6; cursor: default; }
.actions { display: flex; flex-wrap: wrap; gap: .7em; margin: 0 0 1.2em; }
.actions form { margin: 0; }
.panel, .boxed, .starting { padding: .6em 1.1em; margin: 0 0 1em; background: var(--surface);
  border: 1px solid var(--border); border-radius: 10px; }
.boxed.warn { background: var(--warn-bg); border-color: var(--warn-border); }
.panels { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0 1em; }
@media (max-width: 52em) { .panels { grid-template-columns: minmax(0, 1fr); } }
.boxed p:last-child, .panel p:last-child { margin-bottom: .6em; }
table.status { width: 100%; margin: 0 0 1.2em; border-collapse: collapse;
  background: var(--surface); border: 1px solid var(--border); }
table.status th, table.status td { padding: .35em .7em; text-align: left; vertical-align: top;
  border: 1px solid var(--border); }
table.status th { width: 30%; background: var(--code); }
table.status td { overflow-wrap: anywhere; }
@media (max-width: 36em) {
  table.status, table.status tbody, table.status tr { display: block; }
  table.status th, table.status td { display: block; width: auto; }
  table.status th { border-bottom: 0; }
}
.project form { display: flex; flex-wrap: wrap; gap: .6em; align-items: center;
  margin: .2em 0; }
.project select { flex: 1 1 12em; max-width: 22em; min-width: 0; padding: .4em .5em; font: inherit;
  color: var(--text); background: var(--field); border: 1px solid var(--border);
  border-radius: 6px; }
.project small, .quote, .steps li { color: var(--muted); }
.project small { display: block; margin-top: .3em; }
.codebox { position: relative; margin: 0 0 1em; }
.codebox pre { margin: 0; padding: .8em 3em .8em 1em; overflow-x: auto; font-size: 90%;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  background: var(--code); border: 1px solid var(--border); border-radius: 6px; }
.codebox .copy-button { position: absolute; top: .4em; right: .4em; display: flex;
  align-items: center; justify-content: center; width: 2em; height: 2em; padding: 0;
  color: var(--muted); cursor: pointer; background: transparent;
  border: 1px solid transparent; border-radius: 4px; }
.codebox .copy-button:hover, .codebox .copy-button:focus-visible { color: var(--link);
  border-color: var(--border); }
.codebox .copy-button svg { width: 1.1em; height: 1.1em; }
.starting { text-align: center; }
.starting-icon { display: block; width: 64px; height: 64px; margin: .4em auto 1em; }
.starting .status { margin: 0 0 1em; }
.steps { display: inline-block; margin: 0 0 1em; padding-left: 1.6em; text-align: left; }
.steps li.now, .steps li.done { color: var(--text); }
.steps li.now { font-weight: bold; }
.steps li.done::marker { content: "\\2713  "; color: var(--link); }
.quote { min-height: 1.6em; margin: 0; font-style: italic; font-size: 90%; }
details.help { margin: 0 0 1.2em; }
details.help summary { color: var(--link); cursor: pointer; }
""".replace("%DARK%", APP_DARK)
    .replace("%LIGHT_BAR%", BAR["light"])
    .replace("%DARK_BAR%", BAR["dark"])
    + brand_icon_css()
)

APP_TEMPLATE = (
    """<!doctype html>
<html lang="en"%%SCHEME%%><head><meta charset="utf-8"><title>%%TITLE%%</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
%%THEME%%
<link rel="icon" href="/icons/prod/favicon.ico" sizes="any">
<link rel="icon" type="image/png" href="/icons/prod/favicon-96x96.png">
<link rel="apple-touch-icon" href="/icons/prod/apple-touch-icon.png">
<style>"""
    + APP_CSS
    + """</style></head>
<body><header class="bar"><img src="/icons/prod/web-app-manifest-192x192.png" alt="">
<strong>Assistant</strong>%%NAV%%</header>
<main><h1>%%TITLE%%</h1>%%BODY%%</main>%%SCRIPT%%</body></html>
"""
)

# In the installed app window, a page that has an app version moves to it,
# taking the scheme (only) along: the app page is the one that reads it. The page
# is hidden (in the app's background colour) while the app page is fetched, or the
# site's page would show until it arrives; a failed move shows it, as it was, after
# 3 s. The colour is the scheme in the address, else the one the server read from
# the cookie (%SCHEME%), else the system's.
APP_REDIRECT = """
<script>
if (["standalone", "minimal-ui", "window-controls-overlay"].some(function (mode) {
  return matchMedia("(display-mode: " + mode + ")").matches;
})) {
  var scheme = new URLSearchParams(location.search).get("scheme");
  var pick = scheme === null ? %SCHEME% : scheme;
  var dark = pick === "dark" ||
    (pick !== "light" && matchMedia("(prefers-color-scheme: dark)").matches);
  var root = document.documentElement;
  var before = root.style.background;
  root.style.visibility = "hidden";
  root.style.background = dark ? "#11181c" : "#f3f6f7";
  setTimeout(function () {
    root.style.visibility = "";
    root.style.background = before;
  }, 3000);
  location.replace(%TARGET% + (scheme === null ? "" : "?scheme=" + encodeURIComponent(scheme)));
}
</script>
"""


def theme_meta(scheme: str) -> str:
    """The window's title bar colour: the scheme chosen, else the system's."""
    if scheme in SCHEMES:
        return f'<meta name="theme-color" content="{BAR[scheme]}">'
    return "".join(
        f'<meta name="theme-color" content="{BAR[name]}" media="(prefers-color-scheme: {name})">'
        for name in SCHEMES
    )


def app_path(url: str) -> str:
    """The app version of a page or form path, or `url` when it has none."""
    if url == "/":
        return APP_PREFIX + "/"
    found = APP_LINKS.fullmatch(url)
    return f"{APP_PREFIX}/{found[1]}" if found else url


def app_links(body: str) -> str:
    return LINK_ATTRIBUTE.sub(lambda m: f"{m[1]}={m[2]}{app_path(m[3])}{m[2]}", body)


def app_nav(path: str, connections: bool) -> str:
    items = [("Home", APP_PREFIX + "/")]
    if connections:
        items.append(("Connections", APP_PREFIX + "/connections"))
    items.append(("Server", APP_PREFIX + "/server"))
    links = []
    for label, href in items:
        here = ' aria-current="page"' if path.rstrip("/") == href.rstrip("/") else ""
        links.append(f'<a href="{href}"{here}>{label}</a>')
    return "<nav>" + "".join(links) + "</nav>"


def app_redirect(path: str, scheme: str = "") -> str:
    target = APP_PAGES.get(path)
    if not target:
        return ""
    return APP_REDIRECT.replace("%TARGET%", json.dumps(target)).replace(
        "%SCHEME%", json.dumps(scheme if scheme in SCHEMES else "")
    )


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


def landing_user(
    name: str, state: str, status: dict, providers: dict, compact: bool = False
) -> str:
    """The start page. `compact` (the app window) leaves out what the bar's links and
    the profile help already say."""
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
    profile_help = PROFILE_HELP if project and "profile" in project and not compact else ""
    if state == "stopped":
        # Starting the server is the user's own same-origin POST, never a page load.
        buttons = (
            '<form class="starts" method="post" action="/_assistant/signin">'
            '<input type="hidden" name="next" value="/">'
            '<button class="button reversed">Open the assistant</button></form>'
        )
    else:
        buttons = button("Open the assistant", "/_assistant/open", "reversed")
    if not compact:
        if providers:
            buttons += button("Connections", "/_assistant/connections")
        buttons += button("Server", "/_assistant/server")
        buttons += button("JupyterHub", "/_assistant/hub")
    buttons += button("Sign out", "/_assistant/logout", "alt2")
    intro = (
        ""
        if compact
        else f"<p>Signed in to JupyterHub as <strong>{xhtml_escape(name)}</strong>.</p>"
    )
    return (
        f"{intro}"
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


def eastern(iso) -> str:
    """An ISO time as "2026-12-09 10:22 EST", "" when it is not one."""
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if t.tzinfo is None:
            return ""
        return f"{t.astimezone(EASTERN):%Y-%m-%d %H:%M %Z}"
    except (ValueError, OverflowError):
        return ""


def token_count(n) -> str:
    """1300000 as "1.3M"."""
    for size, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if abs(n) >= size:
            return f"{n / size:.1f}".removesuffix(".0") + suffix
    return f"{n:g}"


def usage_period(period: dict) -> str:
    """'1.3M of 5M tokens (25%)', and when the count starts again.

    The figure is `quota_used`, what counts against the limit, or `used` from
    a server that sends none. `used` also holds Claude cache tokens, so it is
    only named when it is more than twice that.
    """
    all_used, limit = period.get("used"), period.get("limit")
    used = period["quota_used"] if "quota_used" in period else all_used
    number = (int, float)
    if isinstance(used, number) and isinstance(limit, number) and limit > 0:
        text = f"{token_count(used)} of {token_count(limit)} tokens ({used / limit:.0%})"
    elif isinstance(used, number):
        text = f"{token_count(used)} tokens"
    elif isinstance(limit, number):
        text = f"Not counted yet, of {token_count(limit)} tokens"
    else:
        text = "Not known"
    if (
        "quota_used" in period
        and isinstance(used, number)
        and isinstance(all_used, number)
        and all_used > 2 * used
    ):
        text += f"<br><small>{token_count(all_used)} processed, cache included</small>"
    resets = eastern(period.get("resets")) if period.get("resets") else ""
    if resets:
        text += f"<br><small>Starts again {resets}</small>"
    return text


def usage_cost(cost) -> str:
    """'$64.23 today, $3,459.55 this month'."""
    if not isinstance(cost, dict) or cost.get("currency") != "USD":
        return ""
    number = (int, float)

    def usable(n) -> bool:
        return isinstance(n, number) and not isinstance(n, bool) and n >= 0

    def usd(n) -> str:
        return f"${n:,.2f}" if usable(n) else "not known"

    day, month = cost.get("day"), cost.get("month")
    if not usable(day) and not usable(month):
        return ""

    return f"{usd(day)} today, {usd(month)} this month"


# The same words as the assistant-info plugin's panel, not the gateway's own
# (longer) note, which is cut and reads badly in a table cell.
USAGE_NOTE = "AI Gateway usage metrics displayed here may lag behind usage. Costs are approximate."

USAGE_ERRORS = {
    "not_signed_in": "Sign in to see your usage.",
    "blocked": "Your AI gateway access is blocked.",
}


def usage_section(usage: dict | None) -> str:
    """The user's AI gateway usage, from their server's /assistant/usage."""
    if not isinstance(usage, dict) or usage.get("error") == "not_configured":
        return ""
    figures = usage.get("usage")
    if not usage.get("ok") or not isinstance(figures, dict):
        text = USAGE_ERRORS.get(usage.get("error"), "Usage not available right now.")
        return f"<h2>AI gateway</h2><p>{text}</p>"
    rows = [("Tier", xhtml_escape(str(figures.get("tier") or "unknown")))]
    for label, key in (("Today", "day"), ("This month", "month")):
        period = figures.get(key)
        rows.append((label, usage_period(period if isinstance(period, dict) else {})))
    cost = usage_cost(figures.get("cost"))
    if cost:
        rows.append(("Cost", cost))
    rows.append(("Note", USAGE_NOTE))
    as_of = eastern(figures.get("as_of")) if figures.get("as_of") else ""
    if as_of:
        rows.append(("As of", as_of))
    table = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in rows)
    return f'<h2>AI gateway</h2><table class="status">{table}</table>'


def server_page(
    state: str,
    server: dict,
    now: datetime | None = None,
    versions=(),
    touch_bar: str = "",
    opencode: dict | None = None,
    usage: dict | None = None,
) -> str:
    """The user's assistant server: its state and Start, Stop and Delete, the
    `versions` (name, version or None) that are known, the user's choice of
    OpenCode version (`opencode`, the server's status), the user's AI gateway
    usage (`usage`, the server's /assistant/usage), and links that set the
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
        + usage_section(usage)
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
