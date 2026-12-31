#!/usr/bin/env bash
set -euo pipefail

DISPLAY_NUM="${DISPLAY:-:99}"
DISPLAY_ID="${DISPLAY_NUM#:}"
DISPLAY_ID="${DISPLAY_ID%%.*}"
SCREEN_SPEC="${XVFB_SCREEN:-1280x800x24}"
HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-3200}"

# Start persistent Xvfb for headed real Google Chrome.
Xvfb "${DISPLAY_NUM}" -screen 0 "${SCREEN_SPEC}" -nolisten tcp -ac &
XVFB_PID=$!

UVICORN_PID=""

cleanup() {
    if [ -n "${UVICORN_PID}" ] && kill -0 "${UVICORN_PID}" 2>/dev/null; then
        kill -TERM "${UVICORN_PID}" 2>/dev/null || true
        wait "${UVICORN_PID}" 2>/dev/null || true
    fi
    if kill -0 "${XVFB_PID}" 2>/dev/null; then
        kill -TERM "${XVFB_PID}" 2>/dev/null || true
        wait "${XVFB_PID}" 2>/dev/null || true
    fi
}
trap cleanup SIGTERM SIGINT

# Wait for X11 Unix socket to become ready (bounded 10s).
SOCK_PATH="/tmp/.X11-unix/X${DISPLAY_ID}"
for _ in $(seq 1 50); do
    if ! kill -0 "${XVFB_PID}" 2>/dev/null; then
        echo "ERROR: Xvfb exited unexpectedly during startup" >&2
        exit 1
    fi
    if [ -S "${SOCK_PATH}" ]; then
        break
    fi
    sleep 0.2
done

if [ ! -S "${SOCK_PATH}" ]; then
    echo "ERROR: Xvfb socket ${SOCK_PATH} did not appear in time" >&2
    exit 1
fi

export DISPLAY="${DISPLAY_NUM}"
uvicorn app.main:app --host "${HOST}" --port "${PORT}" &
UVICORN_PID=$!

wait "${UVICORN_PID}"
EXIT_CODE=$?
cleanup
exit "${EXIT_CODE}"
