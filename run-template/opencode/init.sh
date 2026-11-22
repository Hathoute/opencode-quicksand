#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
set -a
# shellcheck disable=SC1091
source "$SCRIPT_DIR/.env"
set +a

# supergateway watches a NATIVE pid: on Windows hosts, $$ is an MSYS-emulated
# pid that Node cannot see ("--exitWithProcess: process ... is not running"),
# so translate it through `ps -W` and fall back to $$ where that is unavailable.
exit_pid="$$"
while read -r pid _ppid _pgid winpid _rest; do
  if [ "$pid" = "$$" ] && [ -n "${winpid:-}" ]; then
    exit_pid="$winpid"
    break
  fi
done < <(ps -W 2>/dev/null || true)

npx -y supergateway@4.2.2 \
  --config "$SCRIPT_DIR/mcp-gateway.json" \
  --exitWithProcess "$exit_pid" \
  </dev/null >>"$SCRIPT_DIR/mcp-gateway.log" 2>&1 &
