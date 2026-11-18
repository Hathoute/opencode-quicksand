"""Guest network configuration applied after every VM boot."""

import shlex
import socket

from quicksand import Forward, Guest, Host, Sandbox

_DNS_GUEST_PREFIX = "10.0.2."
_DNS_GUEST_START = 101


def dns_forwards(host_servers: list[str]) -> list[Forward]:
    if len(host_servers) > 50:
        raise ValueError("sandbox.dns supports at most 50 host DNS servers")
    return [
        Forward(Guest(f"{_DNS_GUEST_PREFIX}{_DNS_GUEST_START + index}", 53), Host(server, 53))
        for index, server in enumerate(host_servers)
    ]


def guest_dns_servers(host_servers: list[str]) -> list[str]:
    return [f"{_DNS_GUEST_PREFIX}{_DNS_GUEST_START + index}" for index in range(len(host_servers))]


def resolve_https_ipv4(hostnames: list[str]) -> list[str]:
    addresses: list[str] = []
    for hostname in hostnames:
        try:
            answers = socket.getaddrinfo(hostname, 443, socket.AF_INET, socket.SOCK_STREAM)
        except socket.gaierror as error:
            raise RuntimeError(f"could not resolve HTTPS allowlist hostname {hostname}: {error}") from error
        resolved = sorted({answer[4][0] for answer in answers})
        if not resolved:
            raise RuntimeError(f"HTTPS allowlist hostname returned no IPv4 addresses: {hostname}")
        print(f"Resolved HTTPS allowlist hostname: {hostname} -> {', '.join(resolved)}")
        for address in resolved:
            if address not in addresses:
                addresses.append(address)
    return addresses


async def configure_dns(sandbox: Sandbox, host_servers: list[str]) -> None:
    servers = guest_dns_servers(host_servers)
    if not servers:
        return

    script = r'''
set -euo pipefail
rm -f /etc/resolv.conf
for server in "$@"; do
  printf 'nameserver %s\n' "$server" >> /etc/resolv.conf
done
printf 'options use-vc timeout:2 attempts:2\n' >> /etc/resolv.conf
'''
    arguments = " ".join(shlex.quote(server) for server in servers)
    result = await sandbox.execute(f"bash -c {shlex.quote(script)} -- {arguments}", timeout=30)
    if result.exit_code != 0:
        raise RuntimeError(f"failed to configure sandbox DNS: {result.stderr or result.stdout}")
    mappings = [f"{guest}:53->{host}:53" for guest, host in zip(servers, host_servers, strict=True)]
    print(f"DNS (TCP):    {', '.join(mappings)}")
