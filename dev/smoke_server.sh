#!/usr/bin/env bash
# Smoke test of the server extension alone: jupyter_server + fake launcher +
# fake Entra. No Hub, no router. Run from the repository root:
#   pixi run bash dev/smoke_server.sh
set -euo pipefail
cd "$(dirname "$0")/.."

export SMOKE_TOKEN="${SMOKE_TOKEN:-smoke-$(python -c 'import secrets;print(secrets.token_hex(8))')}"
export SMOKE_PORT="${SMOKE_PORT:-8899}"
# Default only when unset: an empty value means "use the real 127.H1.H2.1".
export N2SNASSISTANT_PUBLISH_ADDRESS="${N2SNASSISTANT_PUBLISH_ADDRESS-127.0.0.1}"
run=dev/.run/standalone
rm -rf "$run" && mkdir -p "$run"

# The token goes only to a server of ours: the port must be free before, and
# held by this user (/proc/net/tcp, as the extension checks) before the first
# request; it never appears on a command line (curl reads it from stdin, the
# WebSocket client from the environment).
free='import socket, sys
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", int(sys.argv[1])))'
if ! python -c "$free" "$SMOKE_PORT" 2> /dev/null; then
    echo "port $SMOKE_PORT on 127.0.0.1 is taken; set SMOKE_PORT" >&2
    exit 1
fi

python dev/fake_entra.py --port 8600 > "$run/entra.log" 2>&1 &
entra=$!
# A home of its own: the server reads ~/.config/n2snassistant.json and the remembered
# profile under $XDG_STATE_HOME, which a developer may have.
mkdir -p "$run/home"
HOME="$(pwd)/$run/home" XDG_STATE_HOME="$(pwd)/$run/home/state" \
    jupyter server --config dev/jupyter_server_config_standalone.py > "$run/server.log" 2>&1 &
server=$!
cleanup() {
    kill "$server" "$entra" 2> /dev/null || true
    # simpervisor's signal handler can lose its SystemExit (raised while Python
    # runs a weakref callback, "Exception ignored"): then the server stays up.
    for _ in $(seq 1 50); do
        kill -0 "$server" 2> /dev/null || break
        sleep 0.2
    done
    kill -9 "$server" 2> /dev/null || true
    pkill -f "$(pwd)/dev/fake_bwopencode2.py" 2> /dev/null || true
    wait "$server" "$entra" 2> /dev/null || true
}
trap cleanup EXIT

base="http://127.0.0.1:${SMOKE_PORT}"
api() { curl --config - "$@" <<< "header = \"Authorization: token ${SMOKE_TOKEN}\""; }
# 0: held by this user only (or, without /proc/net/tcp, not known); 1: not yet;
# 2: held by someone else.
listener() {
    python -c '
import os, sys
from n2snassistant.server.opencode import listener_uids
uids = listener_uids("127.0.0.1", int(sys.argv[1]))
sys.exit(0 if uids is None or uids == {os.getuid()} else 1 if not uids else 2)
' "$SMOKE_PORT"
}
for _ in $(seq 1 100); do
    rc=0
    listener || rc=$?
    [[ $rc -eq 2 ]] && { echo "port $SMOKE_PORT is held by another user" >&2; exit 1; }
    [[ $rc -eq 0 ]] && break
    sleep 0.2
done
[[ $rc -eq 0 ]] || { echo "port $SMOKE_PORT is not held by this user; no token sent" >&2; exit 1; }
for _ in $(seq 1 50); do
    api -fs "${base}/api/status" > /dev/null 2>&1 && break
    sleep 0.2
done

fail=0
check() {
    local name=$1 want=$2 got=$3
    if [[ "$got" == *"$want"* ]]; then
        printf 'ok   %s\n' "$name"
    else
        printf 'FAIL %s: wanted %q in %q\n' "$name" "$want" "$got"
        fail=1
    fi
}
is_empty() { [[ -f "$1" && ! -s "$1" ]] && echo yes || echo no; }

# Without the token the proxy never reaches the launcher: a 302 to the login
# page (a browser-looking request) or 403 (an API one), never 200 or 401.
unauth="$(curl -s -o /dev/null -w '%{http_code}' "${base}/opencode/api/info")"
check "proxy needs auth" "yes" "$([[ "$unauth" == 302 || "$unauth" == 403 ]] && echo yes || echo "no ($unauth)")"
# The holder makes the (empty) token files at once, for the launcher to mount;
# where the sign-in is required (here), no sandbox starts before it.
api -s "${base}/assistant/status" > /dev/null
check "token file present (empty) before sign-in" "yes" "$(is_empty "$run/creds/aifapim/token")"
check "no sandbox before the sign-in" "403" "$(api -s -o /dev/null -w '%{http_code}' "${base}/opencode/api/info")"

# Sign-in: start -> follow the authorize URL at the fake Entra -> finish.
start="$(api -s -X POST -H 'Content-Type: application/json' -d '{"user":"jdoe"}' "${base}/assistant/auth/start")"
check "auth/start gives url" "code_challenge_method=S256" "$start"
authorize_url="$(python -c 'import json,sys;print(json.loads(sys.argv[1])["authorize_url"])' "$start")"
state="$(python -c 'import json,sys;print(json.loads(sys.argv[1])["state"])' "$start")"
location="$(curl -s -o /dev/null -w '%{redirect_url}' "${authorize_url}&prompt=none")"
code="$(python -c 'import sys,urllib.parse as u;print(u.parse_qs(u.urlparse(sys.argv[1]).query)["code"][0])' "$location")"
finish="$(api -s -X POST -H 'Content-Type: application/json' -d "{\"code\":\"$code\",\"state\":\"$state\"}" "${base}/assistant/auth/finish")"
check "auth/finish ok" '"ok": true' "$finish"
check "auth/finish account" 'jdoe@example.org' "$finish"
status="$(api -s "${base}/assistant/status")"
check "status signed in" '"signed_in": true' "$status"
check "status has both tokens" '"observability"' "$status"
mode() { stat -f '%Lp' "$1" 2> /dev/null || stat -c '%a' "$1"; }
check "token file mode" "600" "$(mode "$run/creds/aifapim/token")"
check "token dir mode" "700" "$(mode "$run/creds/aifapim")"
check "token now filled in" "yes" "$([[ -s "$run/creds/aifapim/token" ]] && echo yes || echo no)"
# A replayed code is refused.
again="$(api -s -X POST -H 'Content-Type: application/json' -d "{\"code\":\"$code\",\"state\":\"$state\"}" "${base}/assistant/auth/finish")"
check "replayed state refused" 'unknown_state' "$again"

# Signed in: the launcher starts, the Basic auth is added, the page and asset come back.
check "proxy /api/info" '"name": "fake-opencode"' "$(api -s "${base}/opencode/api/info")"
check "proxy / (open page)" "fake opencode web ui" "$(api -s "${base}/opencode/")"
check "proxy asset" "fakeOpencode" "$(api -s "${base}/opencode/_assets/app.js")"
check "proxy POST" '"echo": "hello"' "$(api -s -X POST --data hello "${base}/opencode/api/echo")"
check "proxy SSE" 'data: {"tick": 2}' "$(api -s -H 'Accept: text/event-stream' "${base}/opencode/api/event")"
env_json="$(api -s "${base}/opencode/api/env")"
check "launcher cwd" "standalone/project" "$env_json"
check "launcher creds dir" "standalone/creds" "$env_json"
check "the launcher mounts the token file" '"token_present": true' "$env_json"

# A launcher that dies is started again (by simpervisor when it exited with an
# error, by the extension on the next request when it exited cleanly).
pkill -f "$(pwd)/dev/fake_bwopencode2.py" || true
sleep 1
check "launcher restarted after exit" '"name": "fake-opencode"' "$(api -s "${base}/opencode/api/info")"

# WebSocket through the proxy.
ws_out="$(python - "$base" << 'EOF'
import asyncio, os, sys
from tornado.websocket import websocket_connect
from tornado.httpclient import HTTPRequest
base, token = sys.argv[1], os.environ["SMOKE_TOKEN"]
async def main():
    req = HTTPRequest(base.replace("http", "ws") + "/opencode/ws", headers={"Authorization": f"token {token}"})
    ws = await websocket_connect(req)
    await ws.write_message("ping")
    print(await ws.read_message())
    ws.close()
asyncio.run(main())
EOF
)"
check "proxy websocket" "echo:ping" "$ws_out"

# Logout removes the files.
api -s -X POST "${base}/assistant/auth/logout" > /dev/null
check "logout empties token" "yes" "$(is_empty "$run/creds/aifapim/token")"

if [[ $fail -ne 0 ]]; then
    echo "--- server.log"; tail -40 "$run/server.log"
    exit 1
fi
echo "all checks passed"
