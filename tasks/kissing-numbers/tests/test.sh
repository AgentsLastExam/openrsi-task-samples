#!/bin/bash
# Judge entry (RSI-Harness runs /bin/bash /tests/test.sh). Identical in every task.
# 1. retain_submission.py keeps the judged submission (manifest, digest, a copy up to 64 MiB) in
#    /logs/verifier for post-run re-verification; it never affects the verdict.
# 2. judge.py runs the task's checker and writes /logs/verifier/reward.json from its verdict
#    (parameters: judge.json).
set -euo pipefail
python3 -I -B /tests/retain_submission.py || echo "submission digest: unavailable"
exec python3 -I -B /tests/judge.py
