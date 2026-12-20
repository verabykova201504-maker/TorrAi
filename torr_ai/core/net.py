"""Small network helpers (public IP detection and best-effort UPnP port mapping)."""

from __future__ import annotations

import ipaddress
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Iterable
from xml.etree import ElementTree as ET

PUBLIC_IP_ENDPOINTS = (
    "https://api.ipify.org",
    "https://checkip.amazonaws.com",
    "https://ifconfig.me/ip",
)

_SSDP_ADDR = ("239.255.255.250", 1900)
_IGD_STS = (
    "urn:schemas-upnp-org:device:InternetGatewayDevice:1",
    "urn:schemas-upnp-org:service:WANIPConnection:1",
    "urn:schemas-upnp-org:service:WANPPPConnection:1",
)
_SERVICE_TYPES = (
    "urn:schemas-upnp-org:service:WANIPConnection:1",
    "urn:schemas-upnp-org:service:WANPPPConnection:1",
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


def local_lan_ip() -> str | None:
    """Best-effort local LAN IPv4 address (no packets are actually sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            ip = str(sock.getsockname()[0] or "").strip()
    except Exception:
        return None
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if addr.is_private and not addr.is_loopback:
        return ip
    return None


@dataclass(frozen=True)
class PortMapResult:
    ok: bool
    method: str
    external_port: int
    protocol: str
    local_ip: str = ""
    detail: str = ""


def _ssdp_discover(*, timeout: float = 1.5) -> list[str]:
    locations: list[str] = []
    seen: set[str] = set()
    msg = "\r\n".join([
        "M-SEARCH * HTTP/1.1",
        f"HOST: {_SSDP_ADDR[0]}:{_SSDP_ADDR[1]}",
        'MAN: "ssdp:discover"',
        f"MX: {max(1, int(timeout))}",
        "ST: {st}",
        "",
        "",
    ])
    for st in _IGD_STS:
        payload = msg.format(st=st).encode("utf-8")
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.settimeout(timeout)
            sock.sendto(payload, _SSDP_ADDR)
            while True:
                try:
                    data, _addr = sock.recvfrom(4096)
                except socket.timeout:
                    break
                text = data.decode("utf-8", errors="ignore")
                location = ""
                for line in text.splitlines():
                    if line.lower().startswith("location:"):
                        location = line.split(":", 1)[1].strip()
                        break
                if location and location not in seen:
                    seen.add(location)
                    locations.append(location)
        except Exception:
            continue
        finally:
            try:
                if sock is not None:
                    sock.close()
            except Exception:
                pass
    return locations


def _http_get(url: str, *, timeout: float) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "TorrAi/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(256_000)


def _xml_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _iter_control_urls(desc_xml: bytes, location: str) -> Iterable[tuple[str, str]]:
    try:
        root = ET.fromstring(desc_xml)
    except Exception:
        return []
    from urllib.parse import urljoin

    services: list[tuple[str, str]] = []
    for service in root.iter():
        if _xml_local(service.tag) != "service":
            continue
        service_type = ""
        control_url = ""
        for child in list(service):
            name = _xml_local(child.tag)
            value = (child.text or "").strip()
            if name == "servicetype":
                service_type = value
            elif name == "controlurl":
                control_url = value
        if not service_type or not control_url:
            continue
        services.append((service_type, urljoin(location, control_url)))
    # Prefer WANIP/WANPPP.
    services.sort(key=lambda item: (0 if item[0] in _SERVICE_TYPES else 1, item[0]))
    return services


def _soap_post(control_url: str, service_type: str, action: str, body_xml: str, *, timeout: float) -> ET.Element | None:
    envelope = (
        "<?xml version=\"1.0\"?>"
        "<s:Envelope xmlns:s=\"http://schemas.xmlsoap.org/soap/envelope/\" "
        "s:encodingStyle=\"http://schemas.xmlsoap.org/soap/encoding/\">"
        "<s:Body>"
        f"<u:{action} xmlns:u=\"{service_type}\">{body_xml}</u:{action}>"
        "</s:Body></s:Envelope>"
    ).encode("utf-8")
    req = urllib.request.Request(
        control_url,
        data=envelope,
        headers={
            "Content-Type": "text/xml; charset=\"utf-8\"",
            "SOAPAction": f'"{service_type}#{action}"',
            "User-Agent": "TorrAi/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read(256_000)
    except urllib.error.HTTPError as exc:
        try:
            payload = exc.read()
        except Exception:
            return None
    except Exception:
        return None
    try:
        return ET.fromstring(payload)
    except Exception:
        return None


def _soap_error_code(root: ET.Element | None) -> int | None:
    if root is None:
        return None
    for el in root.iter():
        if _xml_local(el.tag) == "errorcode":
            try:
                return int((el.text or "").strip())
            except Exception:
                return None
    return None


def map_port_upnp(
    port: int,
    *,
    protocol: str = "TCP",
    local_ip: str | None = None,
    description: str = "TorrAi",
    lease_seconds: int = 0,
    timeout: float = 2.0,
) -> PortMapResult:
    """Best-effort UPnP IGD port mapping. Never raises; returns PortMapResult."""
    proto = protocol.upper().strip() or "TCP"
    if proto not in {"TCP", "UDP"}:
        return PortMapResult(False, "upnp", int(port), proto, detail="unsupported protocol")
    local = (local_ip or local_lan_ip() or "").strip()
    if not local:
        return PortMapResult(False, "upnp", int(port), proto, detail="local LAN IP not found")

    locations = _ssdp_discover(timeout=min(timeout, 2.0))
    if not locations:
        return PortMapResult(False, "upnp", int(port), proto, local_ip=local, detail="no UPnP IGD found")

    for location in locations:
        try:
            desc = _http_get(location, timeout=timeout)
        except Exception:
            continue
        for service_type, control_url in _iter_control_urls(desc, location):
            if service_type not in _SERVICE_TYPES:
                continue
            body = (
                "<NewRemoteHost></NewRemoteHost>"
                f"<NewExternalPort>{int(port)}</NewExternalPort>"
                f"<NewProtocol>{proto}</NewProtocol>"
                f"<NewInternalPort>{int(port)}</NewInternalPort>"
                f"<NewInternalClient>{local}</NewInternalClient>"
                "<NewEnabled>1</NewEnabled>"
                f"<NewPortMappingDescription>{description}</NewPortMappingDescription>"
                f"<NewLeaseDuration>{int(lease_seconds)}</NewLeaseDuration>"
            )
            resp = _soap_post(control_url, service_type, "AddPortMapping", body, timeout=timeout)
            code = _soap_error_code(resp)
            # 718 = ConflictInMappingEntry; try to replace existing mapping.
            if code == 718:
                delete_body = (
                    "<NewRemoteHost></NewRemoteHost>"
                    f"<NewExternalPort>{int(port)}</NewExternalPort>"
                    f"<NewProtocol>{proto}</NewProtocol>"
                )
                _soap_post(control_url, service_type, "DeletePortMapping", delete_body, timeout=timeout)
                resp = _soap_post(control_url, service_type, "AddPortMapping", body, timeout=timeout)
                code = _soap_error_code(resp)
            if resp is not None and code is None:
                return PortMapResult(True, "upnp", int(port), proto, local_ip=local, detail=control_url)
    return PortMapResult(False, "upnp", int(port), proto, local_ip=local, detail="AddPortMapping failed")
