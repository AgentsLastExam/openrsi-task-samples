---
name: task-validation
description: Shared read-only task-file checks and Harness compiler utilities used by route-specific task validators. Not an authoring or execution workflow.
---

# Task validation tools

This package supplies `scripts/task_checks.py`. General and Science own their
validator entrypoints, check sequence and scientific policy. Invoke the selected
route's validator, not this library. It does not build images or run tasks.
