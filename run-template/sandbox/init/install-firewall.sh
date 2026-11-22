#!/usr/bin/env bash
set -euo pipefail

template=/mnt/init/opencode.nft
target=/etc/nftables.conf
work_dir="$(mktemp -d)"
trap 'rm -rf "$work_dir"' EXIT
rendered="$work_dir/opencode.nft"

python3 - "$template" "$rendered" <<'PY'
import ipaddress
import os
import sys
from pathlib import Path

template_path = Path(sys.argv[1])
rendered_path = Path(sys.argv[2])
https = []
for raw in os.environ.get("SANDBOX_FIREWALL_ALLOWED_HTTPS_IPV4", "").split():
    address = ipaddress.ip_address(raw)
    if address.version != 4:
        raise SystemExit(f"HTTPS allowlist address must be IPv4: {raw}")
    canonical = str(address)
    if canonical not in https:
        https.append(canonical)

template = template_path.read_text()
tokens = {
    "__HTTPS_ELEMENTS__": f"elements = {{ {', '.join(https)} }}" if https else "",
}
relay_port = os.environ.get("SANDBOX_SMB_RELAY_PORT", "").strip()
if relay_port and not relay_port.isdigit():
    raise SystemExit(f"SANDBOX_SMB_RELAY_PORT must be a TCP port number: {relay_port}")
tokens["__SMB_RELAY_RULE__"] = (
    f"ip daddr 10.0.2.2 tcp dport {relay_port} counter accept" if relay_port else ""
)
for token, replacement in tokens.items():
    if template.count(token) != 1:
        raise SystemExit(f"nftables template must contain exactly one {token}")
    template = template.replace(token, replacement)
rendered_path.write_text(template)
PY

nft --check --file "$rendered"
install -m 0644 "$rendered" "$target"
nft --file "$target"
systemctl enable nftables
nft list table inet opencode >/dev/null
printf 'Sandbox nftables policy installed\n'
