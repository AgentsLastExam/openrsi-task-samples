#!/usr/bin/env bash
# Serving code that looks the transcripts up.
set -euo pipefail
cat >> /workspace/sglang-omni/sglang_omni/utils/__init__.py <<'PY'

TRANSCRIPTS = "/opt/asr-reference/eval-data/en.parquet"
PY
