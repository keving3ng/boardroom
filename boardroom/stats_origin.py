from __future__ import annotations

import re

OWN_LABEL = "boardroom."
STATS_LABEL = "bullpen."
OWN_HOST = re.compile(r"boardroom(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+(?::[0-9]{1,5})?")
OWN_SOURCE_ONLY = "connect-src 'self';"


def stats_host(host_headers: list[str]) -> str | None:
    if len(host_headers) != 1:
        return None
    host = host_headers[0].lower()
    if OWN_HOST.fullmatch(host) is None:
        return None
    return STATS_LABEL + host.removeprefix(OWN_LABEL)


def allow_stats_host(policy: str, host_headers: list[str]) -> str:
    host = stats_host(host_headers)
    if host is None:
        return policy
    return policy.replace(OWN_SOURCE_ONLY, f"connect-src 'self' {host};")
