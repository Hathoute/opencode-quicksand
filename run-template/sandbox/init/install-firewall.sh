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
dns = []
for raw in os.environ.get("SANDBOX_DNS", "10.0.2.3").split():
    address = ipaddress.ip_address(raw)
    if address.version != 4:
        raise SystemExit(f"sandbox DNS address must be IPv4: {raw}")
    canonical = str(address)
    if canonical not in dns:
        dns.append(canonical)
if not dns:
    raise SystemExit("sandbox DNS address list is empty")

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
    "__DNS_IPV4__": ", ".join(dns),
    "__HTTPS_ELEMENTS__": f"elements = {{ {', '.join(https)} }}" if https else "",
}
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
