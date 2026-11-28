#!/usr/bin/env bash
# evaluate.py trains and scores the recipes on the image's own Python 3.11, with Isaac Sim;
# verify.py turns its outcome into the result on the Python Orbit provides.
set -euo pipefail
outcome=$(mktemp -d)
status=0
python3 -I -u "$PWD/evaluate.py" "$outcome/outcome.json" 2>&1 | tee "$outcome/log" || status=$?
exec "$ORBIT_VERIFY_PYTHON" -I -B verify.py "$outcome/outcome.json" "$outcome/log" "$status"
