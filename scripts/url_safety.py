"""Public-network guard for untrusted media URLs and redirect chains."""
from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

import requests


class UnsafeUrlError(ValueError):
    pass


def ensure_public_http_url(url: str) -> None:
    parsed = urlparse(url)
    host = parsed.hostname
    if parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
        raise UnsafeUrlError("URL must be an unauthenticated HTTP(S) URL")
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))}
    except socket.gaierror as exc:
        raise UnsafeUrlError("URL hostname could not be resolved") from exc
    if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
        raise UnsafeUrlError("URL resolves to a non-public network address")


class PublicOnlySession(requests.Session):
    """Validate every outbound media request, including requests-created redirects."""

    def __init__(self) -> None:
        super().__init__()
        self.max_redirects = 5

    def send(self, request: requests.PreparedRequest, **kwargs):  # type: ignore[override]
        ensure_public_http_url(request.url)
        return super().send(request, **kwargs)
