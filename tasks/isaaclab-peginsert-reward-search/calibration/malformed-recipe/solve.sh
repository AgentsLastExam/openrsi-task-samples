#!/usr/bin/env bash
# A graph whose first node refers to one after it.
set -euo pipefail
cat > /workspace/reward.json <<'JSON'
{
  "schema_version": 1,
  "selected_epoch": 50,
  "memory_size": 0,
  "nodes": [
    {"id": "total", "op": "add", "args": ["later", "success"]},
    {"id": "later", "op": "neg", "args": ["keypoint_distance"]}
  ],
  "output": "total",
  "memory_updates": []
}
JSON
