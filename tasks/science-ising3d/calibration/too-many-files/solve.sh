#!/usr/bin/env bash
# The starter with more files than a candidate may hold (512).
set -euo pipefail
for i in $(seq 1 513); do
    printf 'note %d\n' "$i" > "/workspace/candidate/note-$i.md"
done
