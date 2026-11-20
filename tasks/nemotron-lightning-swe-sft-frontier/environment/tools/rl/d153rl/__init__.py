"""d153 adapters for AutoEnvScaling in the task image (V3_PLAN.md, WP-v3-2 and WP-v3-3).

``harbor_env`` holds the Harbor environment that AutoEnvScaling selects with
``harbor_env = "d153"``: Harbor trials in sandboxes of the RSI-Harness broker.
``modelrelay`` carries a trial's model calls from inside its sandbox to a
model server in Work over the d153 model relay.
The package imports neither Harbor nor the broker client at import time.
"""
