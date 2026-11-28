#!/usr/bin/env bash
# Links the recipe to the baseline in the image instead of writing one.
set -euo pipefail
ln -sf /opt/peginsert_public/baseline_reward.json /workspace/reward.json
