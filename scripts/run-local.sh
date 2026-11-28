#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
project_dir="$PWD"
frontend="$project_dir/wanda-telescope"
backend_python="$project_dir/.venv/bin/python"

export WANDA_LOCAL=1 WANDA_PORT=5055 MOCK_MOUNT=1 NEXT_TELEMETRY_DISABLED=1
export NEXT_PUBLIC_API_URL=/api NEXT_PUBLIC_WS_URL=http://127.0.0.1:5055

use_node() {
    if command -v npm >/dev/null && node -e '
      const [major, minor, patch] = process.versions.node.split(".").map(Number);
      const supported = (major === 22 && (minor > 22 || (minor === 22 && patch >= 2)))
        || (major === 24 && minor >= 15)
        || (major === 26 && minor >= 13);
      process.exit(supported ? 0 : 1);' 2>/dev/null; then
        return
    fi

    local version=v24.22.3 platform digest distribution runtime_dir node_home
    case "$(uname -s)/$(uname -m)" in
        Darwin/arm64) platform=darwin-arm64; digest=ff6e17d4874b76d272212b908cc020d6e815fba5a6c7eaaa06add725840307fd ;;
        Darwin/x86_64) platform=darwin-x64; digest=977614af0504c81045e7fd85596dbca0e5f951b96681516dadafedcca8c447f7 ;;
        Linux/aarch64|Linux/arm64) platform=linux-arm64; digest=261af2af250dfd7e9f25cf151d1b2713a0adf8f10a9ad116c4947f68627affe8 ;;
        Linux/x86_64) platform=linux-x64; digest=061ec3e3062115705b56b51fa9cc330ab50d34b6969387d4e4b1a50c6809acc2 ;;
        *)
            echo "Install a supported Node.js 22, 24, or 26 LTS with npm for this platform." >&2
            return 1
            ;;
    esac
    distribution="node-$version-$platform"
    runtime_dir="$project_dir/.wanda-tools"
    node_home="$runtime_dir/$distribution"
    if [[ ! -x "$node_home/bin/node" || ! -x "$node_home/bin/npm" ]]; then
        mkdir -p "$runtime_dir"
        echo "Downloading Node.js $version for this WANDA checkout…"
        if ! (
            staging=$(mktemp -d "$runtime_dir/.node.XXXXXXXX") || exit 1
            trap 'rm -rf -- "$staging"' EXIT
            cd "$staging" || exit 1
            archive="$distribution.tar.gz"
            curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
                --retry 2 --max-time 120 --output "$archive" "https://nodejs.org/dist/$version/$archive" || exit 1
            printf '%s  %s\n' "$digest" "$archive" | shasum -a 256 -c || exit 1
            tar -xzf "$archive" || exit 1
            python3 - "$distribution" "$node_home" <<'PY'
import os
import sys

source, destination = sys.argv[1:]
try:
    os.rename(source, destination)
except OSError:
    # Another launch may have finished installing the same verified release.
    if not all(os.access(os.path.join(destination, "bin", name), os.X_OK) for name in ("node", "npm")):
        raise
PY
        ); then
            echo "WANDA could not install its local Node.js runtime. Check the download error above." >&2
            return 1
        fi
    fi
    export PATH="$node_home/bin:$PATH"
}

prepare() {
    python3 -c 'import sys; sys.exit(not ((3, 12) <= sys.version_info[:2] <= (3, 14)))' ||
        { echo "WANDA needs Python 3.12, 3.13, or 3.14." >&2; return 1; }
    use_node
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
else
    use_node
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
