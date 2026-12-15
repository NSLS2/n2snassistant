#!/usr/bin/env bash
# Local end-to-end run: JupyterHub (dummy auth, local process spawner) with the
# router as a managed service, the extension in the single-user server, the
# fake bwopencode2 and the fake Entra, GitHub and Slack. Then dev/e2e_test.py drives it.
#   pixi run e2e            # run the checks and stop everything
#   KEEP=1 pixi run e2e     # leave it running to click through at http://127.0.0.1:8700
set -euo pipefail
cd "$(dirname "$0")/.."

# Default only when unset: an empty value means "use the real 127.H1.H2.1".
export N2SNASSISTANT_PUBLISH_ADDRESS="${N2SNASSISTANT_PUBLISH_ADDRESS-127.0.0.1}"
# The test Hub's one password, new for every run: another account on this
# machine can reach its loopback port, and every user it signs in gets a real
# Jupyter server running as you.
E2E_HUB_PASSWORD="$(python -c 'import secrets; print(secrets.token_urlsafe(24))')"
export E2E_HUB_PASSWORD
run=dev/.run/e2e

# Pieces of an earlier run (a Hub stopped with Ctrl-C leaves its proxy behind).
# Only processes of this checkout are matched (the patterns include its path),
# so another checkout's harness is left alone.
here="$(pwd)"
stop_all() {
    pkill -f "jupyterhub -f ${here}/dev/jupyterhub_config.py" 2> /dev/null || true
    pkill -f "${here}/.pixi/.*/configurable-http-proxy.*18001" 2> /dev/null || true
    pkill -f "${here}/.pixi/.*/n2snassistant-router --port 8700" 2> /dev/null || true
    pkill -f "${here}/dev/fake_bwopencode2.py" 2> /dev/null || true
    pkill -f "${here}/dev/fake_entra.py --port 8600" 2> /dev/null || true
    pkill -f "${here}/dev/fake_github.py --port 8610" 2> /dev/null || true
    pkill -f "${here}/dev/fake_slack.py --port 8620" 2> /dev/null || true
}
stop_all
sleep 0.5
rm -rf "$run" && mkdir -p "$run"

python "${here}/dev/fake_entra.py" --port 8600 > "$run/entra.log" 2>&1 &
entra=$!
python "${here}/dev/fake_github.py" --port 8610 > "$run/github.log" 2>&1 &
github=$!
python "${here}/dev/fake_slack.py" --port 8620 --need-secret > "$run/slack.log" 2>&1 &
slack=$!
jupyterhub -f "${here}/dev/jupyterhub_config.py" > "$run/hub.log" 2>&1 &
hub=$!
# shellcheck disable=SC2329  # run by the EXIT trap
cleanup() {
    kill "$hub" 2> /dev/null || true
    wait "$hub" 2> /dev/null || true
    kill "$entra" "$github" "$slack" 2> /dev/null || true
    stop_all
}
trap cleanup EXIT

set +e
python dev/e2e_test.py
rc=$?
set -e
if [[ $rc -ne 0 ]]; then
    echo "--- hub.log (tail)"
    tail -60 "$run/hub.log"
fi
if [[ "${KEEP:-}" == 1 ]]; then
    (umask 077 && printf '%s\n' "$E2E_HUB_PASSWORD" > "$run/hub-password")
    echo "Harness left running: http://127.0.0.1:8700 (user jdoe, password in $run/hub-password). Ctrl-C to stop."
    wait "$hub"
fi
exit $rc
