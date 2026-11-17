#!/bin/sh
# Run the sandbox against the fake server. Needs root, in WSL.
#
#     sudo tools/run_scenarios.sh              # the standard five
#     sudo tools/run_scenarios.sh --all        # every scenario
#     sudo tools/run_scenarios.sh --scenario happy --verbose
#
# The token is generated fresh in /tmp and deleted afterwards: this is a test
# harness, and leaving a credential on disk after a test run is exactly the
# habit that gets one leaked.

set -eu

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(dirname "$HERE")
PYTHON=${PYTHON:-python3}

TOKEN_DIR=$(mktemp -d /tmp/hs-fake-XXXXXX)
TOKEN_FILE="$TOKEN_DIR/token"
trap 'rm -rf "$TOKEN_DIR"' EXIT INT TERM

# Generate a token the same way the real thing does, so the file's mode and
# contents are what the sandbox expects to find.
TOKEN=$(PYTHONPATH="$ROOT/src" "$PYTHON" -c \
    "from heurena_sandbox import token; print(token.load_or_create('$TOKEN_FILE'))")

export HEURENA_TEST_TOKEN="$TOKEN"
export HEURENA_TEST_TOKEN_FILE="$TOKEN_FILE"

PYTHONPATH="$ROOT/src" exec "$PYTHON" "$HERE/fake_server.py" "$@"