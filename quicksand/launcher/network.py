"""Host-side network resolution for sandbox initialization."""

import socket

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
