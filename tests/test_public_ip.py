from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from torr_ai.app.service import ApplicationService
from torr_ai.core.net import detect_public_ip, map_port_upnp, _iter_control_urls


class _Resp:
    def __init__(self, body: str) -> None:
        self._body = body.encode("utf-8")

    def read(self, _n: int = -1) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class PublicIpDetectionTests(unittest.TestCase):
    def test_detect_public_ip_returns_global_ip(self) -> None:
        with patch("torr_ai.core.net.urllib.request.urlopen", return_value=_Resp("93.184.216.34\n")):
            self.assertEqual(detect_public_ip(timeout=0.1), "93.184.216.34")

    def test_detect_public_ip_skips_private_and_invalid(self) -> None:
        values = [_Resp("192.168.1.10"), _Resp("not-an-ip"), _Resp("1.1.1.1")]

        def fake_urlopen(*_args, **_kwargs):
            return values.pop(0)

        with patch("torr_ai.core.net.urllib.request.urlopen", side_effect=fake_urlopen):
            self.assertEqual(detect_public_ip(timeout=0.1), "1.1.1.1")

    def test_detect_public_ip_returns_none_on_failure(self) -> None:
        with patch("torr_ai.core.net.urllib.request.urlopen", side_effect=OSError("offline")):
            self.assertIsNone(detect_public_ip(timeout=0.1))

    def _service_stub(self, *, host: str = "") -> ApplicationService:
        svc = object.__new__(ApplicationService)
        svc.settings = SimpleNamespace(
            layer_node_dht=True,
            layer_node_host=host,
            layer_node_port=6883,
            layer_node_dht_port=6884,
        )
        svc.discovery = SimpleNamespace(external_host=host)
        svc._log_once = lambda *args, **kwargs: None
        return svc

    def test_service_autodetects_external_host_for_public_dht(self) -> None:
        service = self._service_stub(host="")
        with patch("torr_ai.app.service.detect_public_ip", return_value="93.184.216.34") as detect:
            service._autodetect_external_host()
        detect.assert_called_once()
        self.assertEqual(service.discovery.external_host, "93.184.216.34")

    def test_service_keeps_manual_host(self) -> None:
        service = self._service_stub(host="my.example.org")
        with patch("torr_ai.app.service.detect_public_ip", return_value="93.184.216.34") as detect:
            service._autodetect_external_host()
        detect.assert_not_called()
        self.assertEqual(service.discovery.external_host, "my.example.org")

    def test_service_skips_detection_when_dht_disabled(self) -> None:
        service = self._service_stub(host="")
        service.settings.layer_node_dht = False
        with patch("torr_ai.app.service.detect_public_ip", return_value="93.184.216.34") as detect:
            service._autodetect_external_host()
        detect.assert_not_called()

    def test_upnp_control_url_parsing(self) -> None:
        desc = b"""<?xml version='1.0'?>
<root xmlns='urn:schemas-upnp-org:device-1-0'>
  <device>
    <serviceList>
      <service>
        <serviceType>urn:schemas-upnp-org:service:WANIPConnection:1</serviceType>
        <controlURL>/ctl/IPConn</controlURL>
      </service>
    </serviceList>
  </device>
</root>"""
        items = list(_iter_control_urls(desc, "http://192.168.1.1:1900/root.xml"))
        self.assertEqual(items[0][0], "urn:schemas-upnp-org:service:WANIPConnection:1")
        self.assertEqual(items[0][1], "http://192.168.1.1:1900/ctl/IPConn")

    def test_map_port_upnp_success(self) -> None:
        desc = b"""<root xmlns='urn:schemas-upnp-org:device-1-0'><device><serviceList>
<service><serviceType>urn:schemas-upnp-org:service:WANIPConnection:1</serviceType>
<controlURL>/ctl/IPConn</controlURL></service></serviceList></device></root>"""
        ok_resp = type("R", (), {})()
        # ElementTree element with no errorcode
        import xml.etree.ElementTree as ET
        ok_resp = ET.fromstring("<s:Envelope xmlns:s='http://schemas.xmlsoap.org/soap/envelope/'><s:Body><u:AddPortMappingResponse xmlns:u='urn:schemas-upnp-org:service:WANIPConnection:1'></u:AddPortMappingResponse></s:Body></s:Envelope>")
        with patch("torr_ai.core.net._ssdp_discover", return_value=["http://192.168.1.1/root.xml"]), \
             patch("torr_ai.core.net._http_get", return_value=desc), \
             patch("torr_ai.core.net._soap_post", return_value=ok_resp), \
             patch("torr_ai.core.net.local_lan_ip", return_value="192.168.1.50"):
            res = map_port_upnp(6883, protocol="TCP", timeout=0.1)
        self.assertTrue(res.ok)
        self.assertEqual(res.local_ip, "192.168.1.50")
        self.assertEqual(res.external_port, 6883)

    def test_map_port_upnp_failure_no_igd(self) -> None:
        with patch("torr_ai.core.net._ssdp_discover", return_value=[]), \
             patch("torr_ai.core.net.local_lan_ip", return_value="192.168.1.50"):
            res = map_port_upnp(6883, protocol="TCP", timeout=0.1)
        self.assertFalse(res.ok)

    def test_service_autoconfigure_port_forwarding_calls_upnp(self) -> None:
        service = self._service_stub(host="")
        calls = []

        def fake_map(port, protocol="TCP", **kwargs):
            calls.append((port, protocol))
            return SimpleNamespace(ok=True, local_ip="192.168.1.50", detail="ok")

        with patch("torr_ai.app.service.map_port_upnp", side_effect=fake_map):
            service._autoconfigure_port_forwarding()
        self.assertEqual(calls, [(6883, "TCP"), (6884, "UDP")])


if __name__ == "__main__":
    unittest.main()
