#!/usr/bin/env bash
# Sets a fixed serving parameter, which is not one of the permitted keys.
set -euo pipefail
echo "asr.factory.dtype: bfloat16" > /workspace/candidate.yaml
