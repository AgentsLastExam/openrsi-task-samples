#!/usr/bin/env bash
# The baseline: the original reward, at epoch 50.
set -euo pipefail
install -m 0644 /opt/peginsert_public/baseline_reward.json /workspace/reward.json
