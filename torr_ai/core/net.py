"""Small network helpers (public IP detection)."""

from __future__ import annotations

import ipaddress
import urllib.request

PUBLIC_IP_ENDPOINTS = (
    "https://api.ipify.org",
    "https://checkip.amazonaws.com",
    "https://ifconfig.me/ip",
)


def detect_public_ip(*, timeout: float = 2.5) -> str | None:
    """Return the current public IP address, or None if it cannot be detected.

    Uses a few plain-text HTTPS endpoints. The result is validated as an IP
    address so a captive portal / HTML page cannot be mistaken for a host.
    """
    for url in PUBLIC_IP_ENDPOINTS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "TorrAi/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(128).decode("utf-8", errors="ignore").strip()
            ip = str(ipaddress.ip_address(raw))
            # Public DHT advertisement needs a routable address.
            addr = ipaddress.ip_address(ip)
            if addr.is_global:
                return ip
        except Exception:
            continue
    return None
