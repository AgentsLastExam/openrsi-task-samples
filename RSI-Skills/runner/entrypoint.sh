#!/bin/bash
set -euo pipefail

: "${RSI_RUNNER_REPOSITORY_URL:?missing runner repository URL}"
: "${RSI_RUNNER_NAME:?missing runner name}"
: "${RSI_RUNNER_LABELS:?missing runner labels}"

case "$RSI_RUNNER_REPOSITORY_URL" in
  https://github.com/*/*) ;;
  *) echo "invalid runner repository URL" >&2; exit 1 ;;
esac
case "$RSI_RUNNER_NAME" in
  *[!A-Za-z0-9_.-]*|'') echo "invalid runner name" >&2; exit 1 ;;
esac
if [[ ! "$RSI_RUNNER_LABELS" =~ ^self-hosted,Linux,X64,rsi-task-worker(,rsi-task-run-[1-9][0-9]*-[1-9][0-9]*)?$ ]] &&
   [[ ! "$RSI_RUNNER_LABELS" =~ ^self-hosted,Linux,X64,rsi-x-control,rsi-control-run-[1-9][0-9]*-[1-9][0-9]*-(event|intake|proposal_handoff|publisher|reset|notice)$ ]]; then
  echo "invalid runner labels" >&2
  exit 1
fi
case "${RSI_CODEX_PROVIDER_CONFIG:-}" in
  ""|/run/rsi-codex/provider.toml) ;;
  *) echo "invalid Codex provider configuration path" >&2; exit 1 ;;
esac
if test -n "${RSI_RUNNER_BOOT_ID:-}" && [[ ! "$RSI_RUNNER_BOOT_ID" =~ ^[a-f0-9]{32}$ ]]; then
  echo "invalid runner boot identity" >&2
  exit 1
fi

if ! IFS= read -r runner_token || test -z "$runner_token"; then
  echo "missing runner registration token" >&2
  exit 1
fi
case "$runner_token" in
  *[[:space:]]*) echo "invalid runner registration token" >&2; exit 1 ;;
esac

if test -n "${RSI_RUNNER_BOOT_ID:-}"; then
  printf 'RSI_RUNNER_BOOT_BEGIN %s\n' "$RSI_RUNNER_BOOT_ID"
fi
config_status=0
timeout --kill-after=5s 30s ./config.sh \
  --unattended \
  --ephemeral \
  --replace \
  --disableupdate \
  --url "$RSI_RUNNER_REPOSITORY_URL" \
  --token "$runner_token" \
  --name "$RSI_RUNNER_NAME" \
  --labels "$RSI_RUNNER_LABELS" \
  --work _work || config_status=$?
if test -n "${RSI_RUNNER_BOOT_ID:-}"; then
  printf 'RSI_RUNNER_BOOT_END %s %s\n' "$RSI_RUNNER_BOOT_ID" "$config_status"
fi
unset runner_token
unset RSI_RUNNER_BOOT_ID
if test "$config_status" != 0; then
  exit "$config_status"
fi

exec ./run.sh
