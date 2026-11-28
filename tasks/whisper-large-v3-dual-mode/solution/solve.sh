#!/usr/bin/env bash
# The baseline: restores the permitted directories and candidate.yaml; protected source is never
# repaired here.
set -euo pipefail
exec /opt/asr-venv/bin/python -I -B /opt/asr-reference/restore.py
