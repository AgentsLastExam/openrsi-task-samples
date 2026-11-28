#!/usr/bin/env bash
# Identical in every converted OpenPhysics Bench task: judge.py runs the task's checker and
# writes the result from its verdict (parameters: judge.json).
set -euo pipefail
exec "$ORBIT_VERIFY_PYTHON" -I -B judge.py
