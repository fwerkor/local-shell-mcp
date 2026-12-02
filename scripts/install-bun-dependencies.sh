#!/usr/bin/env bash
# Run from the package directory, preserving the checked-in lockfile.
set -euo pipefail
for attempt in 1 2 3; do
    if [[ "$attempt" == 1 ]]; then
        if bun install --frozen-lockfile; then
            exit 0
        fi
    elif bun install --frozen-lockfile --no-cache; then
        exit 0
    fi
    if [[ "$attempt" == 3 ]]; then
        echo "Bun dependency installation failed after three attempts." >&2
        exit 1
    fi
    echo "Bun dependency installation failed (attempt $attempt); retrying." >&2
    sleep $((attempt * 5))
done
