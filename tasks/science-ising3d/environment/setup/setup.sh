#!/usr/bin/env bash
# The agent's writable copy of the starter, absent from the image the verifier starts from.
set -euo pipefail
cp -a /opt/science/starter /workspace/candidate
