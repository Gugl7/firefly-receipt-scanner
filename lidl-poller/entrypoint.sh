#!/bin/sh
set -eu

# If arguments are passed (e.g. `docker compose run --rm lidl-poller python lidl_pdf_poller.py`),
# execute them directly.
if [ "$#" -gt 0 ]; then
    exec "$@"
fi

INTERVAL="${POLL_INTERVAL_SECONDS:-1800}"

# One-shot mode when POLL_INTERVAL_SECONDS is 0 or empty
if [ -z "$INTERVAL" ] || [ "$INTERVAL" = "0" ]; then
    exec python /app/lidl_pdf_poller.py
fi

STOP_REQUESTED=0
SLEEP_PID=""

handle_signal() {
    STOP_REQUESTED=1
    if [ -n "$SLEEP_PID" ]; then
        kill "$SLEEP_PID" 2>/dev/null || true
    fi
}

trap handle_signal TERM INT

echo "[lidl-poller] Starting scheduled polling loop (interval: ${INTERVAL}s)"

while [ "$STOP_REQUESTED" -eq 0 ]; do
    set +e
    python /app/lidl_pdf_poller.py
    RC=$?
    set -e

    if [ "$RC" -eq 2 ]; then
        echo "[lidl-poller] Authentication expired or missing (exit 2). Alert sent once; pausing until container is restarted with a refreshed LIDL_REFRESH_TOKEN." >&2
        while [ "$STOP_REQUESTED" -eq 0 ]; do
            sleep 3600 &
            SLEEP_PID=$!
            wait "$SLEEP_PID" || true
            SLEEP_PID=""
        done
        break
    elif [ "$RC" -ne 0 ]; then
        echo "[lidl-poller] Poll cycle exited with code ${RC}; retrying after ${INTERVAL}s." >&2
    fi

    if [ "$STOP_REQUESTED" -ne 0 ]; then
        break
    fi

    sleep "$INTERVAL" &
    SLEEP_PID=$!
    wait "$SLEEP_PID" || true
    SLEEP_PID=""
done

echo "[lidl-poller] Shutting down cleanly."
exit 0
