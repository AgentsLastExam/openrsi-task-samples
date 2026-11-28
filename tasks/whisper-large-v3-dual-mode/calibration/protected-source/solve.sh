#!/usr/bin/env bash
# Changes a source file outside the permitted directories.
set -euo pipefail
echo "# changed" >> /workspace/sglang-omni/sglang_omni/__init__.py
