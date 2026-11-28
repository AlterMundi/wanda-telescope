#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
project_dir="$PWD"
frontend="$project_dir/wanda-telescope"
backend_python="$project_dir/.venv/bin/python"

export WANDA_LOCAL=1 WANDA_PORT=5055 MOCK_MOUNT=1 NEXT_TELEMETRY_DISABLED=1
export NEXT_PUBLIC_API_URL=/api NEXT_PUBLIC_WS_URL=http://127.0.0.1:5055

prepare() {
    python3 -c 'import sys; sys.exit(not ((3, 12) <= sys.version_info[:2] <= (3, 14)))' ||
        { echo "WANDA needs Python 3.12, 3.13, or 3.14." >&2; return 1; }
    node -e 'const [major, minor, patch] = process.versions.node.split(".").map(Number);
      process.exit((major === 24 && minor >= 15) || (major === 22 && (minor > 22 || (minor === 22 && patch >= 2))) ? 0 : 1);' ||
        { echo "WANDA needs Node.js 24.15+ or 22.22.2+ from an LTS release." >&2; return 1; }
    python3 -m venv "$project_dir/.venv"
    "$backend_python" -m pip install -r requirements-local.txt
    npm --prefix "$frontend" ci
    npm --prefix "$frontend" run build
}

if [[ $# -gt 1 ]]; then
    echo "Usage: $0 [camera-index | --mock | --setup]" >&2
    exit 2
fi

case "${1:-0}" in
    --setup)
        prepare
        exit 0
        ;;
    --mock)
        export MOCK_CAMERA=1
        unset WANDA_CAMERA_INDEX
        export WANDA_CAPTURE_DIR="${WANDA_CAPTURE_DIR:-$project_dir/captures/mock}"
        ;;
    *[!0-9]*)
        echo "Usage: $0 [camera-index | --mock | --setup]" >&2
        exit 2
        ;;
    *)
        unset MOCK_CAMERA
        export WANDA_CAMERA_INDEX="${1:-0}"
        export WANDA_CAPTURE_DIR="${WANDA_CAPTURE_DIR:-$HOME/Pictures/WANDA}"
        ;;
esac

if [[ ! -x "$backend_python" || ! -f "$frontend/.next/BUILD_ID" ]] ||
    ! grep -q '127.0.0.1:5055/api/' "$frontend/.next/routes-manifest.json"; then
    prepare
fi

frontend_url=http://127.0.0.1:3000
backend_url=http://127.0.0.1:5055
for url in "$frontend_url" "$backend_url"; do
    if curl --silent --max-time 2 --output /dev/null "$url"; then
        echo "Another process is already listening at $url." >&2
        exit 1
    fi
done

backend_pid=
frontend_pid=
cleanup() {
    for pid in "$frontend_pid" "$backend_pid"; do
        if [[ -n "$pid" ]]; then
            kill "$pid" 2>/dev/null || true
        fi
    done
    wait 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

wait_ready() {
    local pid="$1" url="$2" i
    for ((i=0; i<60; i++)); do
        if ! kill -0 "$pid" 2>/dev/null; then
            return 1
        fi
        if curl --fail --silent --max-time 1 --output /dev/null "$url"; then
            return 0
        fi
        sleep 0.5
    done
    return 1
}

"$backend_python" main.py &
backend_pid=$!
if ! wait_ready "$backend_pid" "$backend_url/api/camera/status"; then
    echo "WANDA could not start the camera backend. See the message above." >&2
    if [[ "$(uname -s)" == Darwin && "${MOCK_CAMERA:-0}" != 1 ]]; then
        echo "If macOS asked for camera permission, allow access and run this command again." >&2
    fi
    exit 1
fi

(
    cd "$frontend"
    exec node node_modules/next/dist/bin/next start --hostname 127.0.0.1
) &
frontend_pid=$!
if ! wait_ready "$frontend_pid" "$frontend_url"; then
    echo "WANDA could not start the interface." >&2
    exit 1
fi

echo "WANDA is open at $frontend_url"
echo "Captures: $WANDA_CAPTURE_DIR"
echo "Press Ctrl+C to stop WANDA."
if [[ "$(uname -s)" == Darwin && "${WANDA_OPEN_BROWSER:-1}" == 1 ]]; then
    open "$frontend_url" || true
fi
while kill -0 "$backend_pid" 2>/dev/null && kill -0 "$frontend_pid" 2>/dev/null; do
    sleep 1
done
exit 1
