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
    wait "$server" "$entra" 2> /dev/null || true
}
trap cleanup EXIT

base="http://127.0.0.1:${SMOKE_PORT}"
auth=(-H "Authorization: token ${SMOKE_TOKEN}")
for _ in $(seq 1 50); do
    curl -fs "${auth[@]}" "${base}/api/status" > /dev/null 2>&1 && break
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
# With it: the launcher starts, the Basic auth is added, the page and asset come back.
check "proxy /api/info" '"name": "fake-opencode"' "$(curl -s "${auth[@]}" "${base}/opencode/api/info")"
check "proxy / (open page)" "fake opencode web ui" "$(curl -s "${auth[@]}" "${base}/opencode/")"
check "proxy asset" "fakeOpencode" "$(curl -s "${auth[@]}" "${base}/opencode/_assets/app.js")"
check "proxy POST" '"echo": "hello"' "$(curl -s "${auth[@]}" -X POST --data hello "${base}/opencode/api/echo")"
check "proxy SSE" 'data: {"tick": 2}' "$(curl -s "${auth[@]}" -H 'Accept: text/event-stream' "${base}/opencode/api/event")"
env_json="$(curl -s "${auth[@]}" "${base}/opencode/api/env")"
check "launcher cwd" "standalone/project" "$env_json"
check "launcher creds dir" "standalone/creds" "$env_json"
# The token files exist (empty) from the start, so the launcher can mount them.
check "token file present (empty) before sign-in" '"token_present": true' "$env_json"
check "... and empty" "yes" "$(is_empty "$run/creds/aifapim/token")"

# Sign-in: start -> follow the authorize URL at the fake Entra -> finish.
start="$(curl -s "${auth[@]}" -X POST -H 'Content-Type: application/json' -d '{"user":"jdoe"}' "${base}/assistant/auth/start")"
check "auth/start gives url" "code_challenge_method=S256" "$start"
authorize_url="$(python -c 'import json,sys;print(json.loads(sys.argv[1])["authorize_url"])' "$start")"
state="$(python -c 'import json,sys;print(json.loads(sys.argv[1])["state"])' "$start")"
location="$(curl -s -o /dev/null -w '%{redirect_url}' "${authorize_url}&prompt=none")"
code="$(python -c 'import sys,urllib.parse as u;print(u.parse_qs(u.urlparse(sys.argv[1]).query)["code"][0])' "$location")"
finish="$(curl -s "${auth[@]}" -X POST -H 'Content-Type: application/json' -d "{\"code\":\"$code\",\"state\":\"$state\"}" "${base}/assistant/auth/finish")"
check "auth/finish ok" '"ok": true' "$finish"
check "auth/finish account" 'jdoe@example.org' "$finish"
status="$(curl -s "${auth[@]}" "${base}/assistant/status")"
check "status signed in" '"signed_in": true' "$status"
check "status has both tokens" '"observability"' "$status"
mode() { stat -f '%Lp' "$1" 2> /dev/null || stat -c '%a' "$1"; }
check "token file mode" "600" "$(mode "$run/creds/aifapim/token")"
check "token dir mode" "700" "$(mode "$run/creds/aifapim")"
check "token now filled in" "yes" "$([[ -s "$run/creds/aifapim/token" ]] && echo yes || echo no)"
# A replayed code is refused.
again="$(curl -s "${auth[@]}" -X POST -H 'Content-Type: application/json' -d "{\"code\":\"$code\",\"state\":\"$state\"}" "${base}/assistant/auth/finish")"
check "replayed state refused" 'unknown_state' "$again"
# Logout removes the files.
curl -s "${auth[@]}" -X POST "${base}/assistant/auth/logout" > /dev/null
check "logout empties token" "yes" "$(is_empty "$run/creds/aifapim/token")"

# A launcher that dies is started again (by simpervisor when it exited with an
# error, by the extension on the next request when it exited cleanly).
pkill -f "$(pwd)/dev/fake_bwopencode2.py" || true
sleep 1
check "launcher restarted after exit" '"name": "fake-opencode"' "$(curl -s "${auth[@]}" "${base}/opencode/api/info")"

# WebSocket through the proxy.
ws_out="$(python - "$base" "$SMOKE_TOKEN" << 'EOF'
import asyncio, sys
from tornado.websocket import websocket_connect
from tornado.httpclient import HTTPRequest
base, token = sys.argv[1], sys.argv[2]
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

if [[ $fail -ne 0 ]]; then
    echo "--- server.log"; tail -40 "$run/server.log"
    exit 1
fi
echo "all checks passed"
