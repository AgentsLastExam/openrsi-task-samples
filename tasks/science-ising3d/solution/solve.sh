#!/usr/bin/env bash
# The baseline: the starter, which is explicitly insufficient.
set -euo pipefail
mkdir -p /workspace/candidate
cp -a /opt/science/starter/. /workspace/candidate/
