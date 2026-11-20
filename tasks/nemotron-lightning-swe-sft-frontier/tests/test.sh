#!/bin/bash
# d153 v2 Judge entry (DESIGN_v3 1.4 and 2.2). The harness runs this file
# inside the task image with /tests read only and /workspace the round
# snapshot. It checks the operator only mode variables against the Judge's
# own lists (tests/judge.py MODE_VALUES and RUN_KINDS; the Judge then checks
# which run kind applies to which mode), gives the Judge a private home
# under /tmp and runs tests/judge.py with the NeMo Evaluator venv's
# interpreter, isolated (-I) and without bytecode (-B). The run kinds are
# official and pilot-fast (decision 28 a retired pilot and pilot-raw). In a
# round of the unofficial pilot-fast run kind every line carries the label,
# this one too.
set -euo pipefail
umask 077

label=""
if [ "${RSI_D153_RUN_KIND:-}" = "pilot-fast" ]; then
    label=" label=unofficial"
fi
mode="${RSI_D153_MODE:-score}"
case "$mode" in
    score | released | control | final | raw-released | gate | gate-swe | gate-swe-online | gate-tb21 | probe | smoke) ;;
    *)
        printf 'd153 status=infrastructure_error code=mode%s\n' "$label"
        exit 3
        ;;
esac
run_kind="${RSI_D153_RUN_KIND:-official}"
case "$run_kind" in
    official | pilot-fast) ;;
    *)
        printf 'd153 status=infrastructure_error code=mode%s\n' "$label"
        exit 3
        ;;
esac
export RSI_D153_MODE="$mode" RSI_D153_RUN_KIND="$run_kind"
export HOME=/tmp/d153-home
mkdir -p -m 700 "$HOME"
cd /workspace
exec /opt/venvs/nel/bin/python -I -B /tests/launch.py
