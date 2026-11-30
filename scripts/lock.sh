#!/bin/sh
# Regenerate pinned dependency locks for the Docker/CI/Render target (Linux, Python 3.11).
# Run after changing dependencies in pyproject.toml, then commit both lock files.
set -e
cd "$(dirname "$0")/.."
for spec in "requirements.lock:" "requirements-dev.lock:--extra dev"; do
    out="${spec%%:*}"
    extra="${spec#*:}"
    # shellcheck disable=SC2086
    uv pip compile pyproject.toml $extra \
        --python-version 3.11 \
        --python-platform x86_64-unknown-linux-gnu \
        --custom-compile-command "scripts/lock.sh" \
        --output-file "$out"
done
