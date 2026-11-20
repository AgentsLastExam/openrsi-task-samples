#!/bin/bash
set -euo pipefail
cd /workspace
exec /opt/venvs/data/bin/python -I /opt/task-tools/restore.py
